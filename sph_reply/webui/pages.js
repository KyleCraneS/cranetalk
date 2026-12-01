/* 视频号评论助手 —— 线索、作品、话术、设置、记录。 */
'use strict';

function download(href) {
  const a = h('a', {href, download: ''});
  document.body.append(a);
  a.click();
  a.remove();
}

function miniKpi(tone, iconName, value, label) {
  return h('div', {class: 'mk'}, tile(tone, iconName), h('div', {}, h('b', {text: fmtNum(value)}), h('span', {text: label})));
}

/** 把一个值填回设置表单的一项（重画后放回没保存的改动用）。f 是 fields 里的 {el, kind}，没有这项就不动。 */
function fillField(f, val) {
  if (!f) return;
  if (f.kind === 'radio') { const r = f.el.querySelector('input[value="' + val + '"]'); if (r) r.checked = true; }
  else if (f.kind === 'words') f.el.value = val.join('、');
  else if (f.kind === 'bool') f.el.checked = !!val;
  else f.el.value = Number.isNaN(val) ? '' : val;
}

// =====================================================================
// 线索
// =====================================================================

VIEWS.leads = {
  title: '线索',
  mount(root) {
    this.filter = 'open';
    this.q = '';
    this.items = [];
    this.kpis = h('div', {class: 'mini-kpis'});
    this.body = h('div', {class: 'card-b'}, skeleton(6));
    const search = h('input', {type: 'search', placeholder: '搜昵称、评论或备注', 'aria-label': '搜索线索',
      oninput: () => { this.q = search.value.trim(); this.render(); }});
    this.seg = h('div', {class: 'seg seg--sm', role: 'radiogroup', 'aria-label': '跟进状态'});
    const card = h('section', {class: 'card leads'},
      cardHead('violet', 'lead', '线索', '留了联系方式或者问价格、问怎么买的评论，自动收在这里',
        [h('label', {class: 'search', style: 'width:240px;flex:none'}, icon('search'), search),
         btn('导出表格', {kind: 'sm', icon: 'download', onclick: () => download('/api/export.csv' + App.q({scope: 'leads'}))})]),
      h('div', {class: 'page-h'}, this.seg), this.body);
    root.append(h('div', {class: 'page'}, this.kpis, card));
    this.load();
  },
  refresh(state) { this.renderKpis(state); },
  async load() {
    try {
      this.items = (await api('GET', '/comments' + App.q({tab: 'leads'}))).items;
    } catch (e) {
      this.body.replaceChildren(empty('alert', '线索没有读出来', e.message, btn('重试', {icon: 'sync', onclick: () => this.load()})));
      return;
    }
    if (App.state) this.renderKpis(App.state);
    this.render();
  },
  renderKpis(st) {
    const sm = st.summary;
    const done = this.items.filter(c => c.lead_status === 'done').length;
    this.kpis.replaceChildren(miniKpi('violet', 'lead', sm.leads, '全部线索'), miniKpi('coral', 'spark', sm.leads_today, '今天新来的'),
      miniKpi('amber', 'inbox', sm.leads_open, '还没跟进'), miniKpi('jade', 'check', done, '已经跟进'));
  },
  render() {
    const counts = {open: 0, done: 0, invalid: 0, all: this.items.length};
    for (const c of this.items) counts[c.lead_status === 'done' ? 'done' : c.lead_status === 'invalid' ? 'invalid' : 'open']++;
    this.seg.replaceChildren(...[['open', '还没跟进'], ['done', '已跟进'], ['invalid', '无效'], ['all', '全部']].map(([key, label]) =>
      h('button', {type: 'button', role: 'radio', 'aria-checked': String(this.filter === key), onclick: () => { this.filter = key; this.render(); }}, label + ' ' + counts[key])));
    const q = this.q.toLowerCase();
    const rows = this.items.filter(c => (this.filter === 'all' || (this.filter === 'open' ? !c.lead_status : c.lead_status === this.filter))
      && (!q || (c.nickname + c.content + c.note).toLowerCase().includes(q)));
    if (!rows.length) {
      this.body.replaceChildren(empty('lead', this.items.length ? '这一栏是空的' : '还没有线索',
        this.items.length ? '换个筛选看看。' : '留了手机号、微信，或者问价格、问怎么买的评论会自动标成线索。线索关键词可以在「设置」里改。'));
      return;
    }
    const now = App.now(), tagged = showAcct();
    this.body.replaceChildren(h('div', {class: 'tbl-wrap'}, h('table', {class: 'tbl'},
      h('thead', {}, h('tr', {}, ['粉丝', '评论', '线索', '回复', '跟进', '备注', '操作'].map((t, i) => h('th', {scope: 'col', class: i === 6 ? 'r' : null}, i === 6 ? h('span', {class: 'sr', text: t}) : t)))),
      h('tbody', {}, rows.map(c => {
        const status = h('select', {class: 'select', 'aria-label': '跟进状态', onchange: () => this.save(c, {status: status.value}, status)},
          Object.entries(LEAD_STATUS).map(([k, v]) => h('option', {value: k, selected: c.lead_status === k, text: v})));
        const note = h('input', {class: 'note-in', placeholder: '写备注…', maxlength: '500', 'aria-label': '备注', value: c.note,
          onkeydown: e => { if (e.key === 'Enter') note.blur(); },
          onblur: () => { if (note.value.trim() !== c.note) this.save(c, {note: note.value}, note); }});
        return h('tr', {},
          h('td', {}, h('div', {class: 'who'}, avatar(c.nickname, c.avatar), h('div', {style: 'min-width:0'}, h('b', {text: c.nickname || '匿名'}),
            h('small', {class: 'num', text: fmtTime(c.created_at, now)}), tagged ? acctTag(c.account_nickname) : null))),
          h('td', {}, h('span', {class: 'clip2', text: showText(c.content)}), h('small', {class: 'muted clip', text: c.post.title ? '《' + c.post.title + '》' : ''})),
          h('td', {}, h('div', {class: 'chips'}, c.lead.map(k => h('span', {class: 'chip chip--violet', text: LEAD[k] || k})))),
          h('td', {}, statusPill(c.status)),
          h('td', {}, status), h('td', {}, note),
          h('td', {class: 'r'}, h('a', {class: 'btn btn--sm', href: commentLink(c, 'leads')}, c.status === 'sent' ? '查看' : '去回复')));
      })))));
  },
  async save(c, change, el) {
    el.disabled = true;
    try {
      const fresh = await api('POST', cpath(c.account_id, c.id, '/lead'), change);
      Object.assign(c, {lead_status: fresh.lead_status, note: fresh.note});
      toast(change.status !== undefined ? '已标为「' + LEAD_STATUS[fresh.lead_status] + '」' : '备注已保存');
      if (change.status !== undefined) { this.render(); App.refresh(); }
    } catch (e) {
      toast(e.message, 'err');
    } finally {
      el.disabled = false;
    }
  },
};

// =====================================================================
// 作品
// =====================================================================

const POST_SORTS = [['read_count', '播放最多'], ['comment_count', '评论最多'], ['open', '待处理最多'], ['create_time', '最新发布']];

VIEWS.posts = {
  title: '作品',
  mount(root) {
    this.sort = 'read_count';
    this.grid = h('div', {class: 'posts'}, skeleton(4));
    const sel = h('select', {class: 'select', style: 'width:auto', 'aria-label': '排序', onchange: () => { this.sort = sel.value; this.render(); }},
      POST_SORTS.map(([k, v]) => h('option', {value: k, text: v})));
    root.append(h('div', {class: 'page'},
      h('div', {class: 'page-h'}, h('p', {class: 'muted', text: '每次同步会检查最近发布的作品。点一个作品，只看它下面的评论。'}), h('span', {class: 'grow'}),
        h('label', {class: 'sort'}, '排序', sel)),
      this.grid));
    this.load();
  },
  async load() {
    try {
      this.items = (await api('GET', '/posts' + App.q())).items;
      App.postMap = new Map(this.items.map(p => [App.postKey(p), p]));
    } catch (e) {
      this.grid.replaceChildren(empty('alert', '作品没有读出来', e.message, btn('重试', {icon: 'sync', onclick: () => this.load()})));
      return;
    }
    this.render();
  },
  render() {
    if (!this.items.length) {
      const none = !App.accounts().length;
      this.grid.replaceChildren(none
        ? empty('users', '还没有绑定账号', '绑定视频号并同步之后，它最近发布的作品会出现在这里。', btn('添加账号', {kind: 'primary', icon: 'plus', onclick: e => App.addAccount(e.currentTarget)}))
        : empty('video', '还没有同步到作品', '同步之后，最近发布的作品会出现在这里。',
          btn('立即同步', {kind: 'primary', icon: 'sync', onclick: e => App.syncNow(e.currentTarget).then(() => this.load())})));
      return;
    }
    const tagged = showAcct();
    const rows = this.items.slice().sort((a, b) => b[this.sort] - a[this.sort]);
    this.grid.replaceChildren(...rows.map((p, i) => {
      const go = () => App.go('#/comments' + query({tab: 'all', post: p.export_id}));
      const cov = p.seen_comments ? p.replied / p.seen_comments * 100 : 0;
      return h('button', {type: 'button', class: 'post', onclick: go, title: '只看这条作品的评论'},
        h('div', {class: 'post-top'}, thumb(p, i),
          h('div', {style: 'min-width:0;flex:1'}, h('p', {class: 'post-t clip2', text: postName(p)}),
            h('p', {class: 'post-d num', text: p.create_time ? fullDate(p.create_time) + ' 发布' : ''}),
            tagged || p.open ? h('div', {class: 'post-tags'}, tagged ? acctTag(p.account_nickname) : null, p.open ? pill('human', 'inbox', '待处理 ' + p.open) : null) : null)),
        h('div', {class: 'post-stats'}, [['播放', p.read_count], ['赞', p.like_count], ['收藏', p.fav_count], ['转发', p.forward_count], ['评论', p.comment_count]]
          .map(([k, v]) => h('div', {}, h('b', {text: fmtNum(v)}), h('span', {text: k})))),
        h('div', {class: 'post-cov'}, '已回复', meter(cov, '已回复 ' + Math.round(cov) + '%'),
          p.seen_comments ? h('b', {text: p.replied + ' / ' + p.seen_comments}) : h('span', {text: '还没有评论'})));
    }));
  },
};

// =====================================================================
// 话术：关键词规则、快捷回复、范例、试一试
// =====================================================================

/** 关键词规则卡片（话术页、账号设置页共用）。规则存在账号 aid 上。 */
function ruleCards(items, aid, reload) {
  const base = '/accounts/' + aid + '/rules/';
  return items.map(r => {
    const words = r.keywords.join('、');
    const sw = h('input', {type: 'checkbox', role: 'switch', checked: r.enabled, 'aria-label': '启用规则：' + words,
      onchange: () => busy(null, async () => { await api('PUT', base + r.id, {enabled: sw.checked}); toast(sw.checked ? '规则已启用' : '规则已停用'); reload(); })});
    return h('article', {class: 'rule' + (r.enabled ? '' : ' is-off')},
      h('div', {class: 'rule-h'}, h('div', {class: 'chips'}, r.keywords.map(k => h('span', {class: 'chip chip--amber', text: k}))), h('span', {class: 'grow'}),
        r.shared ? h('span', {class: 'chip', text: '所有视频号共用'}) : null,
        r.mode === 'exact' ? pill('ok', 'check', '原样回复') : pill('wait', 'spark', '交给 AI 参考'),
        h('label', {class: 'switch', title: r.enabled ? '已启用' : '已停用'}, sw, h('i'))),
      h('div', {class: 'rule-a'}, r.answers.map(a => h('p', {text: a}))),
      h('div', {class: 'rule-m'}, h('span', {}, '命中 ', h('b', {class: 'num', text: r.hits}), ' 次'), r.answers.length > 1 ? h('span', {text: r.answers.length + ' 个答案随机挑'}) : null,
        h('span', {class: 'grow', style: 'flex:1'}),
        btn('修改', {kind: 'ghost sm', icon: 'edit', aria: '修改规则：' + words, onclick: () => openRuleEditor(r, r.id, '', reload, aid)}),
        btn('删除', {kind: 'ghost sm', icon: 'trash', aria: '删除规则：' + words, onclick: async e => {
          const b = e.currentTarget;
          if (!(await confirmBox('删除这条规则？', '关键词：' + words + '。删除后不能恢复。', '删除', true))) return;
          await busy(b, async () => { await api('DELETE', base + r.id); toast('规则已删除'); reload(); });
        }})));
  });
}

/** 话术页下拉里一个号的叫法：「名字 · 平台」（名字是备注，没有就是昵称）；同一平台下名字还重复的，再加「 · 号 id」。
 *  好几个号常常同名（同一个人在视频号、小黑盒、抖音上用一样的昵称），只写昵称分不清。 */
function scriptsAcctLabel(x, list) {
  const a = x.account, name = dispName(a), pname = PLATFORM_NAME(a.platform);
  const twin = list.some(y => y.account.id !== a.id && y.account.platform === a.platform && dispName(y.account) === name);
  return name + ' · ' + pname + (twin ? ' · 号 ' + a.id : '');
}

VIEWS.scripts = {
  title: '话术',
  mount(root) {
    this.root = root;
    this.aid = null;
    this.accSig = null;
    this.setup();
  },
  /** 看得到的号变了（状态刚读到、刚绑定第一个号、号被解绑或转走）才重画；平时刷新不动，免得打断正在写的话术。 */
  refresh() {
    const sig = this.sigOf();
    if (sig !== this.accSig) this.setup();
  },
  sigOf() { return App.state ? App.accounts().map(x => [x.account.id, x.account.nickname, x.account.remark || '', x.account.platform].join(':')).join(',') + '|' + App.account : 'loading'; },
  setup() {
    const root = this.root, list = App.accounts();
    this.accSig = this.sigOf();
    if (!App.state) { root.replaceChildren(h('div', {class: 'page'}, h('section', {class: 'card'}, skeleton(6)))); return; }
    if (!list.length) {
      this.aid = null;
      root.replaceChildren(h('div', {class: 'page'}, h('section', {class: 'card'}, empty('users', '先绑定一个账号', '关键词规则和快捷回复按账号保存。绑定视频号之后，就能给它写话术。',
        btn('添加账号', {kind: 'primary', icon: 'plus', onclick: e => App.addAccount(e.currentTarget)})))));
      return;
    }
    let saved = null;
    try { saved = Number(localStorage.getItem('sph-scripts-account')); } catch (e) { /* 不记也行 */ }
    const want = App.account !== 'all' ? App.account : (this.aid || saved);
    this.aid = (list.find(x => x.account.id === want) || list[0]).account.id;
    this.build();
  },
  base() { return '/accounts/' + this.aid; },
  build() {
    const root = this.root, list = App.accounts();
    const me = App.acct(this.aid);
    let pickRow = null;
    if (App.account === 'all' && list.length > 1) {
      const sel = h('select', {class: 'select', id: 'scripts-acct', onchange: () => {
        this.aid = Number(sel.value);
        try { localStorage.setItem('sph-scripts-account', this.aid); } catch (e) { /* 不记也行 */ }
        this.build();
        document.getElementById('scripts-acct').focus();
      }}, list.map(x => h('option', {value: x.account.id, selected: x.account.id === this.aid, text: scriptsAcctLabel(x, list)})));
      pickRow = h('div', {class: 'page-h scripts-pick'}, h('label', {for: sel.id, text: '给哪个号写话术'}), sel,
        h('p', {class: 'muted', text: '规则和快捷回复按账号保存；勾了「我所有的视频号都用」的，在你名下每个视频号都生效。'}));
    } else {
      pickRow = h('div', {class: 'page-h scripts-pick'}, acctTag(me.account.nickname, me.account.avatar),
        h('p', {class: 'muted', text: '这里是这个号的话术。勾了「我所有的视频号都用」的规则和快捷回复，在你名下每个视频号都生效。'}));
    }
    this.rulesEl = h('div', {class: 'rules'}, skeleton(5));
    this.quickEl = h('div', {}, skeleton(3));
    this.exEl = h('div', {}, skeleton(3));
    const newRule = () => openRuleEditor({keywords: [], answers: [], mode: 'exact'}, null, '', () => this.loadRules(), this.aid);
    const left = h('section', {class: 'card'},
      cardHead('amber', 'tag', '关键词规则', '评论里出现关键词，就按你写好的答案回。先于 AI 生效',
        btn('新建规则', {kind: 'primary sm', icon: 'plus', onclick: newRule})),
      this.rulesEl);
    const right = h('div', {class: 'stack'}, this.tryCard(),
      h('section', {class: 'card'}, cardHead('sky', 'bolt', '快捷回复', '写回复时一键插入；没配置 AI 时，自动回复也从这里挑'), this.quickEl),
      h('section', {class: 'card'}, cardHead('jade', 'book', 'AI 学到的范例', '你改过或亲手写的回复会存在这里，AI 模仿它们的语气'), this.exEl));
    root.replaceChildren(h('div', {class: 'page'}, pickRow, h('div', {class: 'cols'}, left, right)));
    this.loadRules();
    this.loadQuick();
    this.loadExamples();
  },

  async loadRules() {
    let items;
    try { items = (await api('GET', this.base() + '/rules')).items; } catch (e) {
      this.rulesEl.replaceChildren(empty('alert', '规则没有读出来', e.message, btn('重试', {icon: 'sync', onclick: () => this.loadRules()})));
      return;
    }
    const newRule = () => openRuleEditor({keywords: [], answers: [], mode: 'exact'}, null, '', () => this.loadRules(), this.aid);
    if (!items.length) {
      this.rulesEl.replaceChildren(empty('tag', '还没有关键词规则', '比如评论问「多少钱」，就固定回「价格在主页置顶视频里」。命中规则的评论不用等 AI，回得又快又准。',
        btn('新建第一条规则', {kind: 'primary', icon: 'plus', onclick: newRule})));
      return;
    }
    this.rulesEl.replaceChildren(...ruleCards(items, this.aid, () => this.loadRules()));
  },

  async loadQuick() {
    let items;
    try { items = (await api('GET', this.base() + '/quick-replies')).items; } catch (e) {
      this.quickEl.replaceChildren(empty('alert', '没有读出来', e.message, btn('重试', {icon: 'sync', onclick: () => this.loadQuick()})));
      return;
    }
    const input = h('input', {class: 'input', placeholder: '比如：谢谢支持，会继续更新的～', maxlength: '200', 'aria-label': '新的快捷回复',
      onkeydown: e => { if (e.key === 'Enter') add.click(); }});
    const shared = h('input', {type: 'checkbox', class: 'check'});
    const add = btn('添加', {kind: 'tint', icon: 'plus', onclick: e => busy(e.currentTarget, async () => {
      if (!input.value.trim()) { input.focus(); return; }
      await api('POST', this.base() + '/quick-replies', {text: input.value.trim(), shared: shared.checked});
      toast('已添加');
      this.loadQuick();
    })});
    this.quickEl.replaceChildren(
      items.length ? h('ul', {class: 'qlist'}, items.map(q => h('li', {}, h('p', {text: q.text}),
        iconBtn('trash', '删除这条快捷回复', async e => {
          const b = e.currentTarget;
          if (!(await confirmBox('删除这条快捷回复？', q.text, '删除', true))) return;
          await busy(b, async () => { await api('DELETE', this.base() + '/quick-replies/' + q.id); toast('已删除'); this.loadQuick(); });
        })))) : h('p', {class: 'muted', style: 'font-size:13px', text: '还没有快捷回复。'}),
      h('div', {class: 'add-row'}, input, add),
      h('label', {class: 'check-row check-row--sm'}, shared, h('span', {text: '我所有的视频号都能用这条'})));
  },

  async loadExamples() {
    let items;
    try { items = (await api('GET', this.base() + '/examples')).items; } catch (e) {
      this.exEl.replaceChildren(empty('alert', '没有读出来', e.message, btn('重试', {icon: 'sync', onclick: () => this.loadExamples()})));
      return;
    }
    if (!items.length) {
      this.exEl.replaceChildren(h('p', {class: 'muted', style: 'font-size:13px;line-height:1.6', text: '还没有范例。你在评论页改过再发、或者亲手写的回复，发出后会自动存进来（最多 100 条）。'}));
      return;
    }
    this.exEl.replaceChildren(h('ul', {class: 'ex'}, items.slice(0, 30).map(x => h('li', {},
      h('p', {class: 'q clip', text: '评论：' + showText(x.comment)}),
      h('div', {class: 'a'}, h('p', {text: x.reply}), iconBtn('trash', '删掉这条范例', async e => {
        const b = e.currentTarget;
        if (!(await confirmBox('删掉这条范例？', 'AI 以后不再参考它。', '删除', true))) return;
        await busy(b, async () => { await api('DELETE', this.base() + '/examples/' + x.id); toast('已删除'); this.loadExamples(); });
      }, 'icon-btn--sm'))))),
      items.length > 30 ? h('p', {class: 'muted', style: 'font-size:12px;margin-top:8px', text: '只列出最新 30 条，共 ' + items.length + ' 条'}) : '');
  },

  tryCard() {
    const comment = h('textarea', {class: 'textarea', rows: '2', placeholder: '输入一条评论，比如：这个多少钱？', maxlength: '500', 'aria-label': '试一条评论'});
    const title = h('input', {class: 'input', placeholder: '作品标题（可不填）', maxlength: '100', 'aria-label': '作品标题'});
    const out = h('div', {class: 'try-out'});
    const run = btn('试一试', {kind: 'primary', icon: 'flask', onclick: e => busy(e.currentTarget, async () => {
      if (!comment.value.trim()) { comment.focus(); return; }
      out.replaceChildren(skeleton(2));
      const r = await api('POST', this.base() + '/try', {comment: comment.value, title: title.value});
      const via = {rule: '直接用了关键词规则', 'rule+ai': 'AI 参考关键词规则写的', ai: 'AI 写的', template: '从快捷回复里挑的'}[r.via] || '';
      if (r.outcome === 'reply') out.replaceChildren(h('p', {class: 'bubble', text: r.text}), h('p', {class: 'muted', style: 'font-size:12px;margin-top:6px', text: via + '。不会真的发出去。'}));
      else if (r.outcome === 'human') out.replaceChildren(h('div', {class: 'callout callout--amber'}, icon('alert'), h('div', {}, h('b', {text: '这条会转给你人工处理'}), h('p', {text: r.text}))));
      else out.replaceChildren(h('div', {class: 'callout callout--slate'}, icon('x'), h('div', {}, h('b', {text: '这条会被忽略'}), h('p', {text: r.text}))));
    })});
    comment.addEventListener('keydown', e => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) run.click(); });
    return h('section', {class: 'card'}, cardHead('violet', 'flask', '试一试', '假设来了这样一条评论，看看会怎么回。不会真的发出'),
      h('div', {class: 'stack', style: 'gap:10px'}, comment, h('div', {class: 'add-row', style: 'margin:0'}, title, run)), out);
  },
};

// =====================================================================
// 设置
// =====================================================================

const SECTIONS = [
  ['reply', '回复方式', 'send'], ['persona', '我的平台人设', 'user'], ['ai', 'AI 怎么回', 'spark'], ['filter', '过滤与线索', 'filter'],
  ['limits', '发送节奏', 'timer'], ['sync', '同步', 'sync'], ['notify', '通知', 'bell'], ['data', '导出数据', 'download'],
];
const PLATFORM_NAME = code => ((App.state && App.state.platforms) || []).reduce((n, p) => (p.code === code ? p.name : n), code);
const MODE_TEXT = {
  review: ['我确认后发', 'AI 写好回复放进「待处理」，你点了才发。最稳妥，适合刚开始用。'],
  delay: ['延迟自动发', 'AI 写好后先等一会儿，这段时间你可以改或撤回；没动它就自动发出。'],
  auto: ['全自动', 'AI 写好就排进发送队列，按发送节奏发出。拿不准的评论仍然转给你。'],
};

VIEWS.settings = {
  title: '设置',
  mount(root, params) {
    this.form = null;
    this.personaText = null;
    this.personas = null;
    this.personaDrafts = {};
    this.personaTab = params && params.persona ? params.persona : this.personaTab;
    this.jump = params && params.persona ? 'persona' : '';
    this.root = h('div', {class: 'page'}, skeleton(8));
    root.append(this.root);
    this.load();
  },
  dirty() {
    const drafts = Object.entries(this.personaDrafts || {});
    const persona = this.personas && drafts.some(([code, text]) => this.personas[code] && text.trim() !== this.personas[code].persona);
    return (!!this.form && Object.keys(this.patch()).length > 0) || !!persona;
  },

  /** 和读进来时相比改了哪些项（逐项比较，不依赖对象里键的顺序）。 */
  patch() {
    const v = this.collect(), out = {};
    for (const sec of Object.keys(v)) for (const key of Object.keys(v[sec])) {
      if (JSON.stringify(v[sec][key]) !== JSON.stringify(this.original[sec][key])) (out[sec] = out[sec] || {})[key] = v[sec][key];
    }
    return out;
  },
  async load() {
    try {
      this.data = await api('GET', '/settings');
    } catch (e) {
      this.root.replaceChildren(empty('alert', '设置没有读出来', e.message, btn('重试', {icon: 'sync', onclick: () => this.load()})));
      return;
    }
    this.original = JSON.parse(JSON.stringify(this.data.settings));
    this.render();
  },

  render() {
    const v = this.data.settings, ai = this.data.ai;
    this.fields = {};
    const num = (sec, key, label, unit, hint, min, max, locked) => {
      const input = h('input', {class: 'input num', type: 'number', inputmode: 'numeric', min, max, value: v[sec][key], id: 'f-' + sec + '-' + key, disabled: !!locked});
      this.fields[sec + '.' + key] = {el: input, kind: 'int'};
      return h('div', {class: 'field'}, h('label', {for: input.id, text: label}), h('div', {class: 'unit'}, input, unit ? h('span', {text: unit}) : null),
               hint ? h('span', {class: 'hint', text: hint}) : null);
    };
    const words = (sec, key, label, hint, span) => {
      const el = h('textarea', {class: 'textarea', rows: '3', id: 'f-' + sec + '-' + key, placeholder: '一行一个，或用顿号分开'});
      el.value = (v[sec][key] || []).join('、');
      this.fields[sec + '.' + key] = {el, kind: 'words'};
      return h('div', {class: 'field' + (span ? ' span2' : '')}, h('label', {for: el.id, text: label}), el, hint ? h('span', {class: 'hint', text: hint}) : null);
    };

    // 回复方式
    const modes = h('div', {class: 'modes', role: 'radiogroup', 'aria-label': '回复方式'}, Object.entries(MODE_TEXT).map(([key, [title, text]]) =>
      h('label', {class: 'mode-card'}, h('input', {type: 'radio', name: 'mode', value: key, checked: v.reply.mode === key}),
        h('b', {}, icon(key === 'review' ? 'user' : key === 'delay' ? 'clock' : 'bolt'), title), h('p', {text}))));
    this.fields['reply.mode'] = {el: modes, kind: 'radio'};

    const hook = h('input', {class: 'input', type: 'url', id: 'f-notify-webhook_url', placeholder: 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…', value: v.notify.webhook_url});
    this.fields['notify.webhook_url'] = {el: hook, kind: 'text'};

    this.preview = h('div', {class: 'preview'});

    const card = (id, sub, ...body) => {
      const [, title, ic] = SECTIONS.find(s => s[0] === id);
      return h('section', {class: 'card', id: 'set-' + id}, cardHead('jade', ic, title, sub), ...body);
    };
    const own = App.accounts().filter(x => !App.state.me || x.owner_id === App.state.me.id).length;
    // 同步频率只有管理员能改（服务器也会拒绝成员改）；旧的单账号模式没有使用者，照旧能改
    const admin = !App.state.me || App.state.me.role === 'admin';
    const intro = h('div', {class: 'set-intro'}, tile('jade', 'sliders'),
      h('div', {}, h('h2', {text: '我的默认设置'}),
        h('p', {text: '作用于你绑定的' + (own ? ' ' + own + ' 个' : '') + '号。某个号想不一样，到「账号」里点它的「设置」单独改；单独改过的项不跟着这里变。'})),
      h('a', {class: 'btn btn--sm', href: '#/accounts'}, icon('users'), '去账号页'));
    this.form = h('div', {class: 'stack'},
      intro,
      card('reply', '决定 AI 写好的回复什么时候发出', modes,
        h('div', {class: 'form-grid', style: 'margin-top:18px'},
          num('reply', 'delay_minutes', '延迟多久再发', '分钟', '只在「延迟自动发」时有用。等待期间你可以改或撤回。', 1, 1440),
          num('reply', 'auto_ratio', '自动回复比例', '%', '只自动回一部分评论，其余的跳过。命中规则和线索的评论不受影响。', 10, 100),
          num('reply', 'min_plays', '播放量门槛', '次播放', '作品播放量到了这个数才自动回复它的评论。0 表示不限。', 0, 100000000))),
      this.personaCard(),
      card('ai', '长度和禁用词', h('div', {class: 'form-grid'},
        h('p', {class: 'field span2 hint-line'}, icon('user'), h('span', {text: '人设（AI 用什么口吻说话）按平台分开设，在上面的「我的平台人设」里改。'})),
        num('reply', 'max_chars', '回复最多几个字', '字', 'AI 写长了会自动让它缩短一次。', 10, 300),
        words('reply', 'banned_words', '禁用词', '回复里出现这些词就不发，转给你处理。'),
        h('div', {class: 'field span2'}, h('span', {class: 'lbl', text: '使用的 AI 模型'}),
          h('dl', {class: 'ro'}, h('dt', {text: '状态'}), h('dd', {text: ai.configured ? '已配置' : '没配置（回复会用快捷回复）'}),
            h('dt', {text: '服务'}), h('dd', {text: ai.provider}), h('dt', {text: '模型'}), h('dd', {text: ai.model || '—'}),
            ai.base_url ? [h('dt', {text: '地址'}), h('dd', {text: ai.base_url})] : null),
          h('span', {class: 'hint', text: 'AI 的地址、模型和密钥在 config.toml 和系统环境变量里改，改完重新启动平台。'})))),
      card('filter', '哪些评论转给你、哪些算线索', h('div', {class: 'form-grid'},
        words('filter', 'flag_keywords', '转人工关键词', '评论里出现这些词，AI 不回，直接交给你。'),
        words('leads', 'intent_keywords', '线索关键词', '评论里出现这些词，标成「有购买意向」的线索。'),
        num('filter', 'min_length', '最短评论字数', '字', '去掉表情和标点后少于这个字数的评论直接忽略。', 1, 20),
        num('sync', 'max_comment_age_days', '只回最近几天的评论', '天', '更早的评论不自动回。0 表示不限。', 0, 365))),
      card('limits', '发得太快容易被风控，宁可慢一点', h('div', {class: 'form-grid'},
        num('limits', 'per_hour', '每小时最多', '条', '', 1, 200), num('limits', 'per_day', '每天最多', '条', '', 1, 2000),
        num('limits', 'min_delay_sec', '两条之间最少隔', '秒', '', 0, 3600), num('limits', 'max_delay_sec', '两条之间最多隔', '秒', '每次在最少和最多之间随机取一个间隔。', 0, 3600),
        h('div', {class: 'span2'}, this.preview))),
      card('sync', '多久去视频号后台看一次新评论', h('div', {class: 'form-grid'},
        num('run', 'interval_seconds', '同步间隔', '秒', admin ? '默认 15 秒，新评论一般半分钟内出现。号很多或遇到平台风控时，调大到 60–300 秒。' : '默认的同步频率只有管理员能改；某个号想快一点或慢一点，到「账号」里点它的「设置」单独改。', 10, 7200, !admin),
        num('sync', 'max_posts', '检查最近几个作品', '个作品', admin ? '' : '只有管理员能改。', 1, 50, !admin))),
      card('notify', '有需要你处理的评论、登录失效时，发消息到群里', h('div', {class: 'form-grid'},
        h('div', {class: 'field span2'}, h('label', {for: 'f-notify-webhook_url', text: '群机器人地址'}), hook,
          h('span', {class: 'hint', text: '支持企业微信、钉钉、飞书的群机器人地址。留空就不发通知。'})),
        h('div', {}, btn('发一条测试通知', {icon: 'bell', onclick: e => busy(e.currentTarget, async () => {
          if (this.dirty()) { toast('先保存设置，再测试', 'info'); return; }
          await api('POST', '/notify/test');
          toast('测试通知已发出，去群里看看');
        })})))),
      card('data', App.account === 'all' ? '评论和线索导出成表格，用 Excel 打开（全部账号）' : '评论和线索导出成表格，用 Excel 打开（只导出当前选中的号）',
        h('div', {class: 'add-row', style: 'margin:0'},
          btn('导出全部评论', {icon: 'download', onclick: () => download('/api/export.csv' + App.q({scope: 'all'}))}),
          btn('只导出线索', {icon: 'download', onclick: () => download('/api/export.csv' + App.q({scope: 'leads'}))}))));

    this.savebar = h('div', {class: 'savebar', hidden: true}, icon('edit'), h('p', {text: '有改动还没保存'}),
      btn('放弃', {kind: 'ghost', onclick: () => { this.render(); }}),
      btn('保存设置', {kind: 'primary', onclick: e => this.save(e.currentTarget)}));
    const anchors = h('nav', {class: 'anchors', 'aria-label': '设置分组'}, SECTIONS.map(([id, title, ic], i) =>
      h('a', {href: '#/settings', class: i ? '' : 'is-on', onclick: e => { e.preventDefault(); document.getElementById('set-' + id).scrollIntoView({behavior: 'smooth', block: 'start'}); }}, icon(ic), title)));
    this.root.replaceChildren(h('div', {class: 'settings'}, anchors, h('div', {}, this.form, this.savebar)));
    this.form.addEventListener('input', () => this.changed());
    this.form.addEventListener('change', () => this.changed());
    this.changed();
    const obs = new IntersectionObserver(entries => {
      for (const en of entries) if (en.isIntersecting) {
        const id = en.target.id.slice(4);
        anchors.querySelectorAll('a').forEach((a, i) => a.classList.toggle('is-on', SECTIONS[i][0] === id));
      }
    }, {rootMargin: '-100px 0px -60% 0px'});
    this.form.querySelectorAll('section.card').forEach(s => obs.observe(s));
    this.obs = obs;
  },
  unmount() { if (this.obs) this.obs.disconnect(); },

  // ---- 我的平台人设：每个平台一份，单独保存（不走下面的「保存设置」） ----
  personaCard() {
    this.personaBox = h('div', {class: 'persona'}, skeleton(3));
    const section = h('section', {class: 'card', id: 'set-persona'},
      cardHead('jade', 'user', '我的平台人设', '每个平台一种说话口吻；你名下这个平台的号，没单独改人设的都用这里的'), this.personaBox);
    if (this.personas) this.renderPersonas(); else this.loadPersonas();
    return section;
  },
  async loadPersonas() {
    try {
      this.personas = await api('GET', '/personas');
    } catch (e) {
      this.personaBox.replaceChildren(empty('alert', '人设没有读出来', e.message, btn('重试', {icon: 'sync', onclick: () => this.loadPersonas()})));
      return;
    }
    this.renderPersonas();
  },
  renderPersonas() {
    const data = this.personas;
    // 只列已开放的平台（还在接入的先不显示）；平台列表还没读到时照接口给的全列
    const order = ((App.state && App.state.platforms) || []).filter(p => p.enabled).map(p => p.code).filter(c => data[c]);
    const codes = order.length ? order : Object.keys(data);
    this.personaDrafts = this.personaDrafts || {};
    if (!codes.includes(this.personaTab)) this.personaTab = codes[0];
    const tabs = codes.map(code => h('button', {type: 'button', role: 'tab', class: 'ptab', id: 'ptab-' + code, 'aria-controls': 'ppanel', 'aria-selected': String(code === this.personaTab),
      tabindex: code === this.personaTab ? '0' : '-1', onclick: () => this.pickPersona(code, true)},
      platformMark(code, 'sm'), h('span', {text: PLATFORM_NAME(code)}),
      data[code].is_default ? null : h('i', {class: 'ptab-dot', title: '已单独设置'}, h('span', {class: 'sr', text: '（已单独设置）'}))));
    const list = h('div', {class: 'ptabs', role: 'tablist', 'aria-label': '选择平台',
      onkeydown: e => { const to = arrowNav(e, tabs, false); if (to) this.pickPersona(to.id.slice(5), true); }}, tabs);
    const code = this.personaTab, item = data[code], name = PLATFORM_NAME(code);
    const text = h('textarea', {class: 'textarea', id: 'persona-text', rows: '5', maxlength: '2000', 'aria-describedby': 'persona-hint'});
    text.value = this.personaDrafts[code] !== undefined ? this.personaDrafts[code] : item.persona;
    this.personaText = text;
    const save = btn('保存人设', {kind: 'primary sm', disabled: text.value.trim() === item.persona, onclick: e => this.savePersona(e.currentTarget, code, {persona: text.value.trim()})});
    text.addEventListener('input', () => { this.personaDrafts[code] = text.value; save.disabled = text.value.trim() === item.persona; });
    const panel = h('div', {class: 'ppanel', role: 'tabpanel', id: 'ppanel', 'aria-labelledby': 'ptab-' + code},
      h('div', {class: 'ppanel-h'},
        item.is_default ? h('span', {class: 'chip', text: '沿用' + name + '预设'}) : h('span', {class: 'chip chip--jade', text: '已单独设置'})),
      h('div', {class: 'field'}, h('label', {for: text.id, text: '在' + name + '上，AI 用什么口吻回复'}), text,
        h('span', {class: 'hint', id: 'persona-hint', text: '用第一人称写：你是谁、说话什么风格、哪些话不说。2 到 2000 个字。'})),
      h('div', {class: 'ppanel-f'},
        item.is_default ? null : btn('恢复预设', {kind: 'ghost sm', icon: 'undo', onclick: e => this.savePersona(e.currentTarget, code, {reset: true})}),
        h('span', {class: 'grow'}), save));
    this.personaBox.replaceChildren(list, panel);
    if (this.jump === 'persona') {
      this.jump = '';
      requestAnimationFrame(() => {
        document.getElementById('set-persona').scrollIntoView({block: 'start'});
        const tab = document.getElementById('ptab-' + code);
        if (tab) tab.focus({preventScroll: true});
      });
    }
  },
  pickPersona(code, focus) {
    this.personaTab = code;
    this.renderPersonas();
    if (focus) document.getElementById('ptab-' + code).focus();
  },
  async savePersona(button, code, body) {
    await busy(button, async () => {
      try {
        this.personas = await api('PUT', '/personas', Object.assign({platform: code}, body));
      } catch (e) {
        formError(this.personaBox.querySelector('.ppanel'), e.message, this.personaText);
        return;
      }
      delete this.personaDrafts[code];
      toast(body.reset ? '已恢复' + PLATFORM_NAME(code) + '的预设人设' : PLATFORM_NAME(code) + '的人设已保存');
      this.renderPersonas();
      const again = document.getElementById('ptab-' + code);
      if (again) again.focus();
    });
  },

  collect() {
    const out = {};
    for (const [path, f] of Object.entries(this.fields || {})) {
      const [sec, key] = path.split('.');
      let val;
      if (f.kind === 'int') val = f.el.value === '' ? NaN : Number(f.el.value);
      else if (f.kind === 'words') val = f.el.value.split(/[\n,，、;；]+/).map(x => x.trim()).filter(Boolean);
      else if (f.kind === 'radio') { const c = f.el.querySelector('input:checked'); val = c ? c.value : ''; }
      else val = f.el.value.trim();
      (out[sec] = out[sec] || {})[key] = val;
    }
    return out;
  },

  changed() {
    const v = this.collect();
    this.savebar.hidden = !Object.keys(this.patch()).length;
    const lim = v.limits;
    const perDay = Math.min(lim.per_day || 0, (lim.per_hour || 0) * 24);
    this.preview.replaceChildren(icon('timer'), h('span', {text: '按现在的设置：每小时最多 ' + (lim.per_hour || 0) + ' 条，一天最多约 ' + perDay + ' 条；两条之间隔 '
      + (lim.min_delay_sec || 0) + '–' + (lim.max_delay_sec || 0) + ' 秒；号登录有效就全天都会发。'}));
  },

  /** 别处（顶栏的回复方式）改了设置：重新读一遍按新值重画。没保存的改动留着，dropped 里的项以新值为准。
   *  还在读、读不出来时不动：下次进来会重读。 */
  async reload(dropped = []) {
    if (!this.data || !this.fields) return;
    const root = this.root;
    let r;
    try { r = await api('GET', '/settings'); } catch (e) { return; }
    if (Shell.view !== this || this.root !== root || !this.fields) return;     // 等的时候换了页、重进了：不动
    const edits = this.patch();
    dropped.forEach(p => { const [sec, key] = p.split('.'); if (edits[sec]) delete edits[sec][key]; });
    this.data = r;
    this.original = JSON.parse(JSON.stringify(r.settings));
    this.render();
    for (const sec of Object.keys(edits)) for (const key of Object.keys(edits[sec])) fillField(this.fields[sec + '.' + key], edits[sec][key]);
    this.changed();
  },

  async save(button) {
    const patch = this.patch();
    for (const sec of Object.keys(patch)) for (const key of Object.keys(patch[sec])) {
      if (Number.isNaN(patch[sec][key])) { toast('有数字没有填', 'err'); this.fields[sec + '.' + key].el.focus(); return; }
    }
    if (patch.reply && patch.reply.mode === 'auto' && !(await confirmBox('切到「全自动」？', 'AI 写好的回复会直接排进发送队列，按发送节奏发出，不再等你确认；待处理里 AI 拟好的回复也一起排进去。拿不准的评论仍然转给你。', '切到全自动'))) return;
    await busy(button, async () => {
      const r = await api('PUT', '/settings', patch);
      this.data = r;
      this.original = JSON.parse(JSON.stringify(r.settings));
      toast('设置已保存' + (r.released ? '；待处理里 ' + r.released + ' 条 AI 拟好的回复已排进发送队列' : '') + (r.held ? '；已排好的 ' + r.held + ' 条回复改成等你确认' : ''));
      this.render();
      await App.refresh();
    });
  },
};

// =====================================================================
// 记录
// =====================================================================

const LOG_FILTERS = [['all', '全部', () => true], ['send', '发送', e => /回复|发送/.test(e.message)], ['sync', '同步', e => e.message.includes('同步')],
                     ['error', '出错', e => e.level !== 'info'], ['login', '登录与设置', e => /登录|暂停|恢复|设置/.test(e.message)]];
const WEEK = '日一二三四五六';

VIEWS.log = {
  title: '记录',
  mount(root) {
    this.filter = 'all';
    this.q = '';
    this.items = [];
    this.list = h('div', {}, skeleton(8));
    const search = h('input', {type: 'search', placeholder: '搜记录内容', 'aria-label': '搜索记录', oninput: () => { this.q = search.value.trim(); this.render(); }});
    this.seg = h('div', {class: 'seg seg--sm', role: 'radiogroup', 'aria-label': '记录类型'});
    root.append(h('div', {class: 'page'}, h('section', {class: 'card'},
      cardHead('slate', 'history', '记录', '同步、发送、登录、出错，助手做过的事都记在这里（保留最近 1000 条）',
        btn('刷新', {kind: 'sm', icon: 'sync', onclick: e => busy(e.currentTarget, () => this.load())})),
      h('div', {class: 'log-tools'}, this.seg, h('label', {class: 'search'}, icon('search'), search)), this.list)));
    this.load();
  },
  async load() {
    try {
      this.items = (await api('GET', '/events' + App.q({limit: 500}))).items;
    } catch (e) {
      this.list.replaceChildren(empty('alert', '记录没有读出来', e.message, btn('重试', {icon: 'sync', onclick: () => this.load()})));
      return;
    }
    this.render();
  },
  render() {
    this.seg.replaceChildren(...LOG_FILTERS.map(([key, label]) => h('button', {type: 'button', role: 'radio', 'aria-checked': String(this.filter === key), text: label,
      onclick: () => { this.filter = key; this.render(); }})));
    const test = LOG_FILTERS.find(f => f[0] === this.filter)[2];
    const rows = this.items.filter(e => test(e) && (!this.q || e.message.includes(this.q)));
    if (!rows.length) { this.list.replaceChildren(empty('history', '没有符合的记录', this.items.length ? '换个筛选或关键词试试。' : '同步、发送这些动作发生后会记在这里。')); return; }
    const now = App.now(), groups = [];
    for (const ev of rows) {
      const d = new Date(ev.ts * 1000);
      const key = d.toDateString();
      if (!groups.length || groups[groups.length - 1].key !== key) {
        const label = sameDay(ev.ts, now) ? '今天' : sameDay(ev.ts, now - 86400) ? '昨天' : fullDate(ev.ts) + ' 周' + WEEK[d.getDay()];
        groups.push({key, label, items: []});
      }
      groups[groups.length - 1].items.push(ev);
    }
    const tagged = showAcct();
    this.list.replaceChildren(...groups.map(g => h('div', {class: 'log-day'}, h('h3', {text: g.label + '（' + g.items.length + ' 条）'}),
      h('ol', {class: 'log-l'}, g.items.map(ev => {
        const [tone, ic] = eventLook(ev);
        return h('li', {class: ev.level === 'error' ? 'is-error' : ''}, h('time', {text: clock(ev.ts)}), tile(tone, ic, 'f-ic'),
          h('p', {}, tagged && ev.account_nickname ? acctTag(ev.account_nickname) : null, showText(ev.message)));
      })))));
  },
};

// =====================================================================
// 账号：上面「账号管理｜分组管理」两个标签。账号管理左栏按平台、分组筛（数字跟着其他筛选变），
// 右边按状态／负责人／运营人／名字筛，宫格或列表，批量操作。
// 整页数据只读一个接口 /api/accounts/overview，操作完也只重读它；单号暂停、同步的回应和总览里那一笔一样，直接换掉那一张。
// =====================================================================

const MODE_NAME = {review: '我确认后发', delay: '延迟自动发', auto: '全自动'};
const PILL_OF = {jade: 'ok', rose: 'err', amber: 'human', slate: 'mute'};
const withFk = (el, key) => { el.dataset.fk = key; return el; };

// 账号状态的文字、颜色、图标（ACC_STATE、acctState）在 core.js：外壳（账号切换器、导航数字）和这一页共用同一套。
/** 状态筛选：「别的程序在管」只在真的有这种号（或正选着它）时出现。 */
const ACC_FILTERS = [['', '全部状态'], ['ok', '正常'], ['login_required', '需要重新扫码'], ['attention', '需要处理'], ['paused', '已暂停'], ['elsewhere', '别的程序在管']];
const ACC_PREFS = 'sph-accounts';       // localStorage：{view: 宫格/列表, platform, group}

/** 账号在这一页的显示名：有备注用备注，没有用平台昵称。 */
const dispName = a => String(a.remark || '').trim() || acctName(a.nickname);
const meId = () => (App.state && App.state.me ? App.state.me.id : null);
/** 换掉一块区域的内容。原生 replaceChildren 会把 null 变成文字「null」，先把空的去掉。 */
const fill = (el, ...kids) => el.replaceChildren(...kids.flat(Infinity).filter(k => k !== null && k !== undefined && k !== false && k !== ''));

function accStatePill(state) {
  const s = ACC_STATE[state] || ACC_STATE.ok;
  return state === 'ok' || !ACC_STATE[state]
    ? h('span', {class: 'pill p-ok has-dot'}, h('i', {class: 'dotok', 'aria-hidden': 'true'}), s.label)
    : h('span', {class: 'pill p-' + PILL_OF[s.tone]}, icon(s.icon), s.label);
}

/** 「3 分钟前」；悬停看完整时间，读屏软件直接读完整时间。 */
function whenCell(ts, suffix) {
  if (!ts) return h('span', {class: 'muted acc-when', text: '还没同步'});
  const full = fullDate(ts) + ' ' + clock(ts) + (suffix || '');
  return h('span', {class: 'acc-when', title: full}, h('span', {'aria-hidden': 'true', text: ago(ts, App.now()) + (suffix || '')}), h('span', {class: 'sr', text: full}));
}

function readAccPrefs() {
  try {
    const v = JSON.parse(localStorage.getItem(ACC_PREFS) || '{}');
    return v && typeof v === 'object' ? v : {};
  } catch (e) { return {}; }
}

function saveAccPrefs(v) {
  try { localStorage.setItem(ACC_PREFS, JSON.stringify(v)); } catch (e) { /* 不记也行 */ }
}

VIEWS.accounts = {
  title: '账号',
  prefetch() { return ['/accounts/overview']; },

  mount(root, params) {
    const saved = readAccPrefs();
    this.mounted = true;
    // 吸顶要的 scroll-padding-top 只在这一页挂着时设（updateSticky），离开时还原成进来之前的值
    this.prevScrollPad = document.documentElement.style.scrollPaddingTop;
    this.tab = params.tab === 'groups' ? 'groups' : 'accounts';
    this.data = null;
    this.err = null;
    this.seq = this.seq || 0;
    this.loadedAt = 0;
    this.liveSig = '';
    this.loading = false;
    this.deferred = false;
    this.people = new Map();
    this.view = saved.view === 'list' ? 'list' : 'grid';
    this.platform = typeof saved.platform === 'string' ? saved.platform : 'all';
    this.group = typeof saved.group === 'string' ? saved.group : 'all';
    this.status = '';
    this.owner = '';
    this.operator = '';
    this.q = '';
    this.pfQ = '';
    if (this.presetOwner) {               // 从「用户」页点「N 个号」过来：只看这个人负责的号
      this.owner = this.presetOwner;
      this.platform = 'all';
      this.group = 'all';
    }
    this.presetOwner = '';
    this.batch = false;
    this.picked = new Set();
    this.listMin = 860;                   // 列表至少要这么宽（表格实际更宽时会调大，见 renderAccounts）
    this.tight = false;
    this.narrow = window.matchMedia ? window.matchMedia('(max-width: 767px)') : null;
    this.onNarrow = () => this.render();
    if (this.narrow && this.narrow.addEventListener) this.narrow.addEventListener('change', this.onNarrow);
    this.onResize = () => { this.checkTight(); this.updateSticky(); };
    window.addEventListener('resize', this.onResize);
    this.build(root);
    if (window.ResizeObserver) { this.watch = new ResizeObserver(() => this.checkTight()); this.watch.observe(this.mainEl); }
    this.render();
    this.load();
    // 至少每分钟重读一次（今天的数字、「几分钟前同步」）；页面在后台时不读
    this.timer = setInterval(() => { if (!document.hidden && Date.now() - this.loadedAt > 55000) this.load(); }, 60000);
  },
  unmount() {
    // 离开这一页：还没回来的总览请求作废（load 看到 seq 变了就丢掉结果），之后的 render、updateSticky 也不再动页面
    this.mounted = false;
    ++this.seq;
    this.loading = false;
    clearInterval(this.timer);
    clearTimeout(this.qTimer);
    if (this.narrow && this.narrow.removeEventListener) this.narrow.removeEventListener('change', this.onNarrow);
    window.removeEventListener('resize', this.onResize);
    if (this.watch) { this.watch.disconnect(); this.watch = null; }
    document.documentElement.style.scrollPaddingTop = this.prevScrollPad || '';
  },
  update(params) {
    const tab = params.tab === 'groups' ? 'groups' : 'accounts';
    if (tab !== this.tab) { this.tab = tab; this.render(); }
  },

  /** 外壳每 4 秒读一次 /api/state：号的清单或状态变了，就重读总览（不逐号请求）。
   * 号多了少了、状态变了、回复方式变了：隔 4 秒以上就重读；只是待处理数、同步中变了：隔 30 秒以上才重读。 */
  refresh(st) {
    if (!this.mounted || !this.data || !st || this.loading) return;
    const live = st.accounts || [];
    if (this.sigOf(live) === this.liveSig) return;
    const since = Date.now() - this.loadedAt;
    const urgent = this.keyOf(live) !== this.keyOf(this.data.items);
    if (since > (urgent ? 4000 : 30000)) this.load();
  },
  sigOf(items) {
    return JSON.stringify((items || []).map(x => [x.account.id, x.state, !!(x.engine && x.engine.syncing), x.summary ? x.summary.todo : 0,
      x.account.nickname, x.mode, x.owner_id]).sort((a, b) => a[0] - b[0]));
  },
  keyOf(items) { return JSON.stringify((items || []).map(x => [x.account.id, x.state, x.owner_id, x.mode]).sort((a, b) => a[0] - b[0])); },

  async load(fresh) {
    if (!this.mounted) return;            // 离开这一页之后（操作的回调晚到）不再读
    const seq = ++this.seq;
    this.loading = true;
    let data;
    try {
      data = await api('GET', '/accounts/overview' + query({fresh: fresh ? 1 : ''}));
    } catch (e) {
      if (seq !== this.seq) return;
      this.loading = false;
      if (!this.data) { this.err = e; this.render(); } else if (fresh) toast('账号列表没有刷新：' + e.message, 'err');
      return;
    }
    if (seq !== this.seq) return;
    this.loading = false;
    this.data = data;
    this.err = null;
    this.loadedAt = Date.now();
    this.liveSig = this.sigOf(data.items);
    this.render();
  },

  // ---- 骨架：只建一次的部分（输入框、下拉在重画时不能丢焦点和输入到一半的字） ----
  build(root) {
    this.tabBtns = [['accounts', '账号管理', 'users'], ['groups', '分组管理', 'tag']].map(([key, label, ic]) =>
      h('button', {type: 'button', role: 'tab', class: 'tab', id: 'acc-tab-' + key, 'aria-controls': 'acc-panel-' + key,
        dataset: {fk: 'tab-' + key, key}, onclick: () => this.setTab(key)}, icon(ic), label));
    const tabs = h('div', {class: 'acc-tabs', role: 'tablist', 'aria-label': '账号页'}, this.tabBtns);
    tabs.addEventListener('keydown', e => { const to = arrowNav(e, this.tabBtns, false); if (to) this.setTab(to.dataset.key); });

    this.pfSearch = h('input', {type: 'search', placeholder: '搜索平台', 'aria-label': '搜索平台',
      oninput: () => { this.pfQ = this.pfSearch.value.trim(); this.render(); }});
    this.pfList = h('div', {class: 'acc-list', role: 'radiogroup', 'aria-labelledby': 'acc-pf-t'});
    this.gpList = h('div', {class: 'acc-list', role: 'radiogroup', 'aria-labelledby': 'acc-gp-t'});
    this.gpNote = h('div', {class: 'acc-none'});
    this.pfNote = h('p', {class: 'acc-none', role: 'status'});
    for (const list of [this.pfList, this.gpList]) {
      list.addEventListener('keydown', e => { const to = arrowNav(e, [...list.querySelectorAll('[role=radio]')], 'both'); if (to) to.click(); });
    }
    const side = h('div', {class: 'acc-side'},
      h('section', {class: 'acc-sec', 'aria-labelledby': 'acc-pf-t'}, h('h2', {class: 'acc-sec-t', id: 'acc-pf-t', text: '平台'}),
        h('label', {class: 'search acc-pf-search'}, icon('search'), this.pfSearch), this.pfList, this.pfNote),
      h('section', {class: 'acc-sec', 'aria-labelledby': 'acc-gp-t'}, h('h2', {class: 'acc-sec-t', id: 'acc-gp-t', text: '分组'}), this.gpList, this.gpNote));

    const sel = (label, key, onchange) => h('select', {class: 'select acc-sel', 'aria-label': label, dataset: {fk: 'f-' + key}, onchange});
    this.statusSel = sel('按状态筛选', 'status', () => { this.status = this.statusSel.value; this.render(); });
    this.ownerSel = sel('按负责人筛选', 'owner', () => { this.owner = this.ownerSel.value; this.render(); });
    this.opSel = sel('按运营人筛选', 'operator', () => { this.operator = this.opSel.value; this.render(); });
    this.searchIn = h('input', {type: 'search', placeholder: '搜索账号名称或备注', 'aria-label': '搜索账号（昵称或备注）', dataset: {fk: 'f-q'},
      oninput: () => {
        clearTimeout(this.qTimer);
        this.qTimer = setTimeout(() => { this.q = this.searchIn.value.trim().toLowerCase(); this.render(); }, 300);
      }});
    this.viewBtns = [['grid', '宫格'], ['list', '列表']].map(([key, label]) => h('button', {type: 'button', 'aria-label': label + '显示', title: label + '显示',
      dataset: {fk: 'v-' + key, key}, onclick: () => this.setView(key)}, icon(key)));
    this.batchBtn = withFk(btn('批量操作', {icon: 'picks', onclick: () => this.setBatch(true)}), 'batch-on');
    this.addBtn = withFk(btn('添加账号', {kind: 'primary', icon: 'plus', onclick: e => App.addAccount(e.currentTarget)}), 'add-top');
    // 第一行：筛选（批量模式下换成批量操作条）；第二行：几个号＋宫格／列表、批量操作、添加账号
    this.filterBar = h('div', {class: 'acc-bar'}, this.statusSel, this.ownerSel, this.opSel,
      h('label', {class: 'search acc-search'}, icon('search'), this.searchIn));
    this.pickedLive = h('span', {class: 'acc-picked', 'aria-live': 'polite'});
    this.batchBar = h('div', {class: 'acc-bar acc-batch', role: 'group', 'aria-label': '批量操作', hidden: true});
    this.sumEl = h('div', {class: 'acc-sum'});
    const metaBar = this.metaBar = h('div', {class: 'acc-meta-bar'}, this.sumEl,
      h('div', {class: 'acc-bar-r'}, h('div', {class: 'seg acc-views', role: 'group', 'aria-label': '显示方式'}, this.viewBtns), this.batchBtn, this.addBtn));
    this.bodyEl = h('div', {class: 'acc-body'});
    this.panelA = h('div', {class: 'acc-layout', role: 'tabpanel', id: 'acc-panel-accounts', 'aria-labelledby': 'acc-tab-accounts'}, side,
      this.mainEl = h('div', {class: 'acc-main'}, this.filterBar, this.batchBar, metaBar, this.bodyEl));
    this.panelG = h('div', {class: 'acc-groups', role: 'tabpanel', id: 'acc-panel-groups', 'aria-labelledby': 'acc-tab-groups', hidden: true});
    this.pageEl = h('div', {class: 'page acc-page'}, tabs, this.panelA, this.panelG);
    // 批量模式下按 Esc 退出（弹窗、菜单自己会先接住 Esc）
    this.pageEl.addEventListener('keydown', e => {
      if (e.key !== 'Escape' || !this.batch || modalOpen || popOpen || this.tab !== 'accounts') return;
      if (e.target.matches && e.target.matches('input[type=search]') && e.target.value) return;
      e.preventDefault();
      this.setBatch(false);
    });
    root.append(this.pageEl);
  },

  setTab(key) {
    if (key === this.tab) return;
    this.tab = key;
    App.setParams(key === 'groups' ? {tab: 'groups'} : {});
    this.render();
  },
  setView(key) {
    this.view = key;
    this.savePrefs();
    this.render();
  },
  setBatch(on) {
    this.batch = on;
    this.picked.clear();
    this.render();
    const target = on ? (this.batchBar.querySelector('#acc-all:not(:disabled)') || this.batchBar.querySelector('[data-fk="b-cancel"]')) : this.batchBtn;
    if (target) target.focus();
  },
  savePrefs() { saveAccPrefs({view: this.view, platform: this.platform, group: this.group}); },
  pick(facet, key) {
    this[facet] = key;
    this.savePrefs();
    this.render();
  },
  hasFilter() { return this.platform !== 'all' || this.group !== 'all' || !!this.status || !!this.owner || !!this.operator || !!this.q; },
  clearFilters() {
    Object.assign(this, {platform: 'all', group: 'all', status: '', owner: '', operator: '', q: '', pfQ: ''});
    this.searchIn.value = '';
    this.pfSearch.value = '';
    this.savePrefs();
    this.render();
    const to = this.batch ? this.pfList.querySelector('[aria-checked="true"]') : this.statusSel;
    if (to) to.focus();
  },
  platforms() { return (this.data && this.data.platforms) || (App.state && App.state.platforms) || []; },
  groupName(gid) {
    const g = gid === null || gid === undefined || !this.data ? null : this.data.groups.find(x => x.id === gid);
    return g ? g.name : '';
  },
  syncedAt(x) { return Math.max(x.account.last_synced_at || 0, (x.engine && x.engine.last_sync_at) || 0); },
  nameMap() { return new Map((this.data ? this.data.items : []).map(x => [x.account.id, dispName(x.account)])); },
  find(aid) { return this.data ? this.data.items.find(x => x.account.id === aid) : undefined; },
  pickedIds() { return (this.data ? this.data.items : []).filter(x => this.picked.has(x.account.id)).map(x => x.account.id); },

  /** 这个号符不符合现在的筛选。skip：算某一组筛选自己的数字时，不算那一组（选了抖音，视频号的数字照样是视频号的）。 */
  match(x, skip) {
    const a = x.account;
    if (skip !== 'platform' && this.platform !== 'all' && a.platform !== this.platform) return false;
    if (skip !== 'group' && this.group !== 'all') {
      const none = a.group_id === null || a.group_id === undefined;
      if (this.group === 'none' ? !none : String(a.group_id) !== this.group) return false;
    }
    if (skip !== 'status' && this.status && x.state !== this.status) return false;
    if (skip !== 'owner' && this.owner) {
      const none = x.owner_id === null || x.owner_id === undefined;
      if (this.owner === 'none' ? !none : String(x.owner_id) !== this.owner) return false;
    }
    if (skip !== 'operator' && this.operator) {
      const ops = x.operators || [];
      if (this.operator === 'none' ? ops.length > 0 : !ops.some(u => String(u) === this.operator)) return false;
    }
    if (this.q && !((a.remark || '') + '\n' + (a.nickname || '')).toLowerCase().includes(this.q)) return false;
    return true;
  },

  // ---- 重画 ----
  render() {
    if (!this.pageEl || !this.mounted) return;      // 已经离开这一页（迟到的回应、还没清掉的回调）：不动
    // 「⋯」菜单开着时不重画（菜单挂在按钮上），关掉菜单后补画
    if (popOpen && this.pageEl.contains(popOpen.anchor)) { this.deferred = true; return; }
    this.deferred = false;
    this.people = new Map(((this.data && this.data.people) || []).map(p => [p.id, p.name]));
    keepFocus(this.pageEl, () => {
      this.tabBtns.forEach(b => {
        const on = b.dataset.key === this.tab;
        b.setAttribute('aria-selected', String(on));
        b.tabIndex = on ? 0 : -1;
      });
      this.panelA.hidden = this.tab !== 'accounts';
      this.panelG.hidden = this.tab !== 'groups';
      if (this.tab === 'groups') this.renderGroups(); else this.renderAccounts();
    });
    this.updateSticky();
  },

  renderAccounts() {
    const d = this.data;
    if (d) {
      if (this.platform !== 'all' && !this.shownPlatforms(d.items).some(p => p.code === this.platform)) this.platform = 'all';
      if (this.group !== 'all' && this.group !== 'none' && !d.groups.some(g => String(g.id) === this.group)) this.group = 'all';
      if (!App.isAdmin()) { this.owner = ''; this.operator = ''; }
    }
    const all = d ? d.items : [];
    const shown = all.filter(x => this.match(x));
    if (this.batch) {                     // 批量模式下换了平台或分组：看不到的号不再算选中
      const keep = new Set(shown.map(x => x.account.id));
      for (const id of [...this.picked]) if (!keep.has(id)) this.picked.delete(id);
    }
    this.renderSide(all);
    this.renderBar(all, shown);
    if (!d) {
      this.sumEl.replaceChildren();
      this.bodyEl.replaceChildren(this.err
        ? empty('alert', '账号没有读出来', this.err.message, btn('重试', {icon: 'sync', onclick: () => { this.err = null; this.render(); this.load(true); }}))
        : this.skeleton());
      return;
    }
    if (!all.length) {
      this.sumEl.replaceChildren();
      this.filterBar.hidden = true;
      this.metaBar.hidden = true;
      this.bodyEl.replaceChildren(this.firstUse());
      return;
    }
    this.metaBar.hidden = false;
    this.renderSum(all, shown);
    if (!shown.length) {
      this.bodyEl.replaceChildren(empty('filter', '没有符合条件的账号', '换个筛选条件，或者清除筛选看全部账号。',
        withFk(btn('清除筛选', {icon: 'x', onclick: () => this.clearFilters()}), 'clear-empty')));
      return;
    }
    // 窄屏（<768px）、或者右边内容区放不下整张表（tight），一律宫格
    const grid = () => h('ul', {class: 'acc-grid', 'aria-label': '账号'}, shown.map(x => h('li', {}, this.card(x))));
    if (this.view !== 'list' || this.syncTight() || (this.narrow && this.narrow.matches)) { this.bodyEl.replaceChildren(grid()); return; }
    const table = this.table(shown);
    this.bodyEl.replaceChildren(table);
    // 表格比内容区宽（名字特别长之类）：记下这个宽度，换成宫格；内容区变宽到放得下时再换回列表（见 checkTight）
    const t = table.querySelector('table');
    if (table.clientWidth && t.scrollWidth > table.clientWidth + 1) {
      this.listMin = t.scrollWidth + 1;
      this.tight = true;
      this.pageEl.classList.add('is-tight');
      this.bodyEl.replaceChildren(grid());
    }
  },

  /** 右边内容区比列表需要的宽度窄（tight）：用宫格，并藏起宫格／列表切换。内容区宽度不随内容变，重画时直接量。 */
  syncTight() {
    const w = this.mainEl ? this.mainEl.clientWidth : 0;
    if (w) {                              // 「分组管理」标签下内容区是隐藏的（宽度 0）：不改
      this.tight = w < this.listMin;
      this.pageEl.classList.toggle('is-tight', this.tight);
    }
    return this.tight;
  },
  /** 窗口或内容区大小变了（ResizeObserver、resize 事件）：tight 变了才重画。 */
  checkTight() {
    const was = this.tight;
    if (this.syncTight() !== was) this.render();
  },

  /** 吸顶：批量操作条贴在顶栏下面，列表表头再贴在它下面；Tab 到的控件不会被它们挡住（scroll-padding-top）。 */
  updateSticky() {
    if (!this.mounted) return;                      // scroll-padding-top 是整页的：只在账号页挂着时设
    const top = document.querySelector('.top');
    const topH = top && getComputedStyle(top).position === 'sticky' ? top.offsetHeight : 0;
    const accounts = this.tab === 'accounts';
    const barH = accounts && this.batch ? this.batchBar.offsetHeight : 0;
    const head = accounts ? this.bodyEl.querySelector('.acc-tbl thead') : null;
    this.pageEl.style.setProperty('--acc-top', topH + 'px');
    this.pageEl.style.setProperty('--acc-bar', barH + 'px');
    document.documentElement.style.scrollPaddingTop = (topH + barH + (head ? head.offsetHeight : 0) + 12) + 'px';
  },

  skeleton() {
    return h('div', {'aria-busy': 'true'}, h('p', {class: 'sr', role: 'status', text: '正在读取账号…'}),
      h('ul', {class: 'acc-grid', 'aria-hidden': 'true'}, [1, 2, 3].map(() => h('li', {}, h('div', {class: 'ac ac--skel'}, skeleton(6))))));
  },

  /** 左栏一项：标志＋名字＋数字。 */
  railItem(kind, key, on, mark, name, list, onpick) {
    const bad = list.filter(x => x.state === 'login_required').length;
    return h('button', {type: 'button', role: 'radio', class: 'acc-pf', 'aria-checked': String(on), tabindex: on ? '0' : '-1',
      dataset: {fk: kind + '-' + key}, title: name, onclick: onpick},
      mark, h('span', {class: 'acc-pf-n', text: name}),
      h('span', {class: 'acc-pf-c num' + (bad ? ' is-bad' : '')}, String(list.length),
        h('span', {class: 'sr', text: ' 个账号' + (bad ? '，' + bad + ' 个需要重新扫码' : '')})));
  },

  /** 左栏和筛选认的平台：已开放的，加上已经有号的（还在接入的平台先不显示）。 */
  shownPlatforms(all) {
    return this.platforms().filter(p => p.enabled || all.some(x => x.account.platform === p.code));
  },

  renderSide(all) {
    if (!this.data) {
      this.pfList.replaceChildren(skeleton(5));
      this.gpList.replaceChildren(skeleton(2));
      this.gpNote.replaceChildren();
      return;
    }
    const base = all.filter(x => this.match(x, 'platform'));
    const q = this.pfQ.toLowerCase();
    const plats = [{code: 'all', name: '全部平台', enabled: true}].concat(this.shownPlatforms(all))
      .filter(p => p.code === 'all' || p.code === this.platform || !q || p.name.toLowerCase().includes(q) || p.code.includes(q));
    const pf = plats.map(p => {
      const list = p.code === 'all' ? base : base.filter(x => x.account.platform === p.code);
      return this.railItem('pf', p.code, p.code === this.platform,
        p.code === 'all' ? h('span', {class: 'pm pm--all', 'aria-hidden': 'true'}, icon('grid')) : platformMark(p.code),
        p.name, list, () => this.pick('platform', p.code));
    });
    this.pfList.replaceChildren(...pf);
    this.pfNote.textContent = q && plats.length === 1 ? '没有叫「' + this.pfQ + '」的平台' : '';

    const gbase = all.filter(x => this.match(x, 'group'));
    const groups = this.data.groups;
    const none = x => x.account.group_id === null || x.account.group_id === undefined;
    const opts = [['all', '全部分组', 'list', gbase]].concat(groups.map(g => [String(g.id), g.name, 'tag', gbase.filter(x => x.account.group_id === g.id)]),
      groups.length ? [['none', '未分组', 'dot', gbase.filter(none)]] : []);
    this.gpList.replaceChildren(...opts.map(([key, name, ic, list]) => this.railItem('gp', key, key === this.group,
      h('span', {class: 'acc-gp-i', 'aria-hidden': 'true'}, icon(ic)), name, list, () => this.pick('group', key))));
    this.gpNote.replaceChildren(...(groups.length ? [] : [h('span', {text: '还没有分组。'}),
      h('button', {type: 'button', class: 'link', dataset: {fk: 'gp-go'}, onclick: () => this.setTab('groups')}, '去建分组')]));
  },

  fillSelect(sel, opts, value) {
    if (value && !opts.some(o => o[0] === value)) opts = opts.concat([[value, '（已选）']]);
    const sig = JSON.stringify(opts);
    if (sel.dataset.sig !== sig) {
      sel.dataset.sig = sig;
      sel.replaceChildren(...opts.map(([v, t]) => h('option', {value: v, text: t})));
    }
    sel.value = value;
  },

  renderBar(all, shown) {
    const admin = App.isAdmin(), me = meId(), d = this.data;
    this.filterBar.hidden = this.batch;
    this.batchBar.hidden = !this.batch;
    // 下拉框只写名称，不在后面加数量
    const sBase = all.filter(x => this.match(x, 'status'));
    this.fillSelect(this.statusSel, ACC_FILTERS.filter(([k]) => k !== 'elsewhere' || this.status === k || sBase.some(x => x.state === k)), this.status);
    this.ownerSel.hidden = !admin;
    this.opSel.hidden = !admin;
    if (admin && d) {
      const names = new Map(d.people.map(p => [p.id, p.name + (p.id === me ? '（我）' : '')]));
      all.forEach(x => {          // 负责人已停用的号：负责人不在 people 里，也要能筛
        if (x.owner_id !== null && x.owner_id !== undefined && !names.has(x.owner_id)) names.set(x.owner_id, (x.owner_name || '用户 ' + x.owner_id) + '（已停用）');
      });
      const owners = [['', '全部负责人']].concat([...names].map(([id, name]) => [String(id), name]));
      if (all.some(x => x.owner_id === null || x.owner_id === undefined)) owners.push(['none', '没有负责人']);
      this.fillSelect(this.ownerSel, owners, this.owner);
      this.fillSelect(this.opSel, [['', '全部运营人']].concat(d.people.map(p => [String(p.id), names.get(p.id)]),
        [['none', '没有运营人']]), this.operator);
    }
    this.viewBtns.forEach(b => b.setAttribute('aria-pressed', String(b.dataset.key === this.view)));
    this.batchBtn.disabled = !all.length;
    this.batchBtn.hidden = this.batch;
    if (this.batch) this.renderBatch(shown);
  },

  renderBatch(shown) {
    const count = this.picked.size, admin = App.isAdmin();
    const allOn = shown.length > 0 && shown.every(x => this.picked.has(x.account.id));
    const some = shown.some(x => this.picked.has(x.account.id));
    const all = h('input', {type: 'checkbox', class: 'check', id: 'acc-all', checked: allOn, disabled: !shown.length, dataset: {fk: 'b-all'},
      onchange: () => { shown.forEach(x => (all.checked ? this.picked.add(x.account.id) : this.picked.delete(x.account.id))); this.render(); }});
    all.indeterminate = some && !allOn;
    const text = '已选 ' + count + ' 个';
    if (this.pickedLive.textContent !== text) this.pickedLive.textContent = text;
    const act = (label, ic, key, run, cls) => withFk(btn(label, {kind: 'sm', cls, icon: ic, disabled: !count, onclick: e => run(e.currentTarget)}), 'b-' + key);
    fill(this.batchBar,
      h('label', {class: 'acc-all'}, all, h('span', {text: '全选'})), this.pickedLive, h('span', {class: 'acc-bsep', 'aria-hidden': 'true'}),
      // 窄屏时这一组按钮单独一行、横着滑（批量条吸顶，不能叠成好几行挡住内容）
      h('div', {class: 'acc-bacts'},
        act('暂停', 'pause', 'pause', b => this.batchRun('pause', null, b, '暂停自动发送')),
        act('恢复', 'send', 'resume', b => this.batchRun('resume', null, b, '恢复自动发送')),
        act('设分组', 'tag', 'group', b => this.groupDialog(this.pickedIds(), b)),
        admin ? act('设运营人', 'users', 'ops', b => this.operatorsDialog(this.pickedIds(), b)) : null,
        admin ? act('转移', 'swap', 'move', b => this.transferDialog(this.pickedIds(), b)) : null,
        act('解绑', 'unlink', 'unbind', b => this.unbindMany(b), 'btn--quiet-danger')),
      h('span', {class: 'grow'}),
      withFk(btn('取消', {kind: 'ghost sm', icon: 'x', onclick: () => this.setBatch(false)}), 'b-cancel'));
  },

  renderSum(all, shown) {
    const bad = shown.filter(x => x.state === 'login_required').length, att = shown.filter(x => x.state === 'attention').length;
    const filtered = this.hasFilter();
    const sig = JSON.stringify([shown.length, all.length, bad, att, filtered]);
    if (sig === this.sumSig && this.sumEl.childNodes.length) return;
    this.sumSig = sig;
    fill(this.sumEl,
      h('p', {}, h('b', {class: 'num', text: shown.length}), ' 个账号', filtered ? h('span', {class: 'muted', text: '（共 ' + all.length + ' 个）'}) : null,
        bad ? h('span', {class: 'is-bad', text: ' · ' + bad + ' 个需要重新扫码'}) : null,
        att ? h('span', {class: 'is-warn', text: ' · ' + att + ' 个需要处理'}) : null),
      // 筛选没结果时下面的空状态里已经有「清除筛选」，这里不再放第二个
      filtered && shown.length ? withFk(btn('清除筛选', {kind: 'ghost sm', icon: 'x', onclick: () => this.clearFilters()}), 'clear-sum') : null);
  },

  firstUse() {
    const on = this.platforms().filter(p => p.enabled).map(p => p.name);
    return h('div', {class: 'acc-first'},
      h('div', {class: 'acc-first-art', 'aria-hidden': 'true'},
        h('span', {class: 'ghost-card'}, h('i', {class: 'g-av'}), h('i'), h('i')),
        h('span', {class: 'ghost-card is-add'}, icon('plus'))),
      h('h2', {text: '还没有账号'}),
      h('p', {text: '绑定' + (on.join('、') || '视频号') + '账号后，助手会替它同步评论、照你的人设拟好回复。新绑定的号先用「我确认后发」，每条回复你点了才发。'}),
      withFk(btn('添加账号', {kind: 'primary lg', icon: 'plus', onclick: e => App.addAccount(e.currentTarget)}), 'add-first'),
      h('p', {class: 'acc-first-n', text: '用手机扫码就能绑定，不用输入密码。'}));
  },

  // ---- 宫格卡片 ----
  card(x) {
    const a = x.account, e = x.engine || {}, id = a.id, fk = 'ac' + id + '-', name = dispName(a), nameId = 'ac-n-' + id;
    const picking = this.batch, picked = this.picked.has(id), today = x.today || {};
    const stat = (value, label) => h('div', {class: 'ac-stat'}, h('dt', {text: label}), h('dd', {class: 'num', text: value === undefined || value === null ? '—' : fmtNum(value)}));
    const sw = h('input', {type: 'checkbox', role: 'switch', checked: !e.paused, disabled: picking || x.state === 'elsewhere', dataset: {fk: fk + 'sw'},
      'aria-label': '「' + name + '」自动发送',
      onchange: async () => {
        sw.disabled = true;
        const ok = await this.setPaused(x, !sw.checked, null, sw.dataset.fk);
        if (!ok && sw.isConnected) { sw.checked = !sw.checked; sw.disabled = false; }
      }});
    return h('article', {class: 'ac is-' + x.state + (picking ? ' is-picking' : '') + (picked ? ' is-picked' : ''), 'aria-labelledby': nameId,
        onclick: picking ? ev => { if (!ev.target.closest('input, button, a, label')) this.togglePick(id); } : null},
      h('header', {class: 'ac-h'},
        picking ? h('span', {class: 'ac-pick'}, h('input', {type: 'checkbox', class: 'check', checked: picked, dataset: {fk: fk + 'pick'}, 'aria-label': '选择「' + name + '」',
          onchange: ev => this.togglePick(id, ev.currentTarget.checked)})) : null,
        h('span', {class: 'ac-av'}, avatar(name, a.avatar, 'lg'),
          x.state === 'login_required' ? h('span', {class: 'ac-av-ov', 'aria-hidden': 'true', text: '失效'}) : null, platformMark(a.platform, 'xs')),
        h('div', {class: 'ac-id'},
          h('h3', {class: 'ac-n', id: nameId, title: name, text: name}),
          h('p', {class: 'ac-sub'}, accStatePill(x.state), h('span', {text: PLATFORM_NAME(a.platform)}),
            a.remark ? h('span', {class: 'ac-nick', title: '平台昵称：' + acctName(a.nickname), text: '昵称 ' + acctName(a.nickname)}) : null,
            e.syncing ? h('span', {class: 'ac-sync'}, icon('sync'), '正在同步') : null)),
        picking ? null : this.menuBtn(x, fk)),
      this.note(x, fk, name),
      h('dl', {class: 'ac-stats'}, stat(today.new, '今日新评论'), stat(today.replied, '今日已回复'), stat(x.summary && x.summary.todo, '待处理')),
      h('div', {class: 'ac-mode'},
        h('div', {class: 'ac-mode-v'}, h('span', {class: 'ac-k', text: '回复方式'}), h('b', {text: MODE_NAME[x.mode] || x.mode}),
          h('span', {class: 'ac-ov' + (x.overrides ? ' is-own' : ''), text: x.overrides ? '这个号单独设置过' : '沿用默认'})),
        h('label', {class: 'switch ac-sw'}, sw, h('i', {'aria-hidden': 'true'}), h('span', {text: '自动发送'}))),
      h('footer', {class: 'ac-meta'}, this.whoTags(x), this.groupTag(a), whenCell(this.syncedAt(x), '同步')));
  },

  /** 卡片里的提示：要重新扫码、要处理的事（原文）、别的程序在管、上次同步出错。批量模式下不放按钮。 */
  note(x, fk, name) {
    const a = x.account, e = x.engine || {}, act = !this.batch;
    if (x.state === 'login_required') {
      return h('div', {class: 'ac-note is-rose'}, icon('alert'), h('div', {},
        h('p', {text: '登录已失效' + (a.invalid_reason ? '（' + a.invalid_reason + '）' : '') + '，这个号的自动回复停下了。重新扫码后会先同步一次再继续。'}),
        act ? withFk(btn('重新扫码', {kind: 'primary sm', icon: 'qr', aria: '重新扫码：' + name, onclick: ev => this.scan(x, ev.currentTarget)}), fk + 'scan') : null));
    }
    if (x.state === 'attention') {
      return h('div', {class: 'ac-note is-amber'}, icon('alert'), h('div', {},
        h('p', {text: a.attention || '这个号有事要你处理。'}),
        act ? withFk(btn('处理好了，恢复自动发送', {kind: 'sm', icon: 'send', aria: '处理好了，恢复自动发送：' + name,
          onclick: ev => this.setPaused(x, false, ev.currentTarget)}), fk + 'resume') : null));
    }
    if (x.state === 'elsewhere') {
      return h('div', {class: 'ac-note is-amber'}, icon('shield'), h('p', {text: '另一个程序正在管理这个号（比如本机还开着旧版助手）。为了不重复回复，这里只能看；关掉那边后，1–2 分钟内会自动接手。'}));
    }
    if (e.last_error) return h('div', {class: 'ac-note is-amber'}, icon('alert'), h('p', {class: 'clip2', title: e.last_error, text: '上次同步出错：' + e.last_error}));
    return null;
  },

  ownerText(x) {
    const me = meId();
    if (x.owner_id === null || x.owner_id === undefined) return '没有负责人';
    if (x.owner_id === me) return '我';
    return x.owner_name || (App.isAdmin() ? '未知用户' : '同事');
  },
  /** 运营人的名字：管理员看得到名字；成员只知道是不是自己（其余写「同事」）。 */
  opText(x) {
    const me = meId(), ops = x.operators || [];
    if (!ops.length) return '';
    const names = ops.map(u => (u === me ? '我' : this.people.get(u) || '同事'));
    return names.length > 2 ? names.slice(0, 2).join('、') + ' 等 ' + names.length + ' 人' : names.join('、');
  },
  whoTags(x) {
    if (!App.isAdmin()) {
      const role = x.role === 'owner' ? '我负责' : x.role === 'operator' ? '我运营' : '';
      return role ? h('span', {class: 'owner-tag'}, icon('user'), role) : null;
    }
    const ops = this.opText(x);
    return [h('span', {class: 'owner-tag', title: '负责人：' + this.ownerText(x)}, icon('user'), h('span', {class: 'tag-k', text: '负责'}), this.ownerText(x)),
      ops ? h('span', {class: 'owner-tag', title: '运营人：' + ops}, icon('users'), h('span', {class: 'tag-k', text: '运营'}), ops) : null];
  },
  groupTag(a) {
    const name = this.groupName(a.group_id);
    return name ? h('span', {class: 'owner-tag', title: '分组：' + name}, icon('tag'), h('span', {class: 'sr', text: '分组 '}), name) : null;
  },

  menuBtn(x, fk) {
    const name = dispName(x.account);
    return h('span', {class: 'acc-menu'}, h('button', {type: 'button', class: 'icon-btn icon-btn--sm acc-more', 'aria-label': '更多操作：' + name, title: '更多操作',
      'aria-haspopup': 'menu', 'aria-expanded': 'false', dataset: {fk: fk + 'menu'}, onclick: ev => this.openMenu(x, ev.currentTarget)}, icon('more')));
  },

  /** 「⋯」菜单：设置、备注、分组、暂停／恢复、同步、扫码、（管理员）运营人和转移、（负责人和管理员）解绑。 */
  openMenu(x, anchor) {
    const a = x.account, paused = !!(x.engine && x.engine.paused), admin = App.isAdmin(), working = x.state !== 'elsewhere';
    this.popMenu(anchor, '「' + dispName(a) + '」的操作', [
      {label: '设置', icon: 'sliders', href: '#/accounts/' + a.id + '/settings'},
      {label: '改备注', icon: 'edit', dialog: true, run: b => this.remarkDialog(x, b)},
      {label: '设分组', icon: 'tag', dialog: true, run: b => this.groupDialog([a.id], b, x)},
      working && {label: paused ? '恢复自动发送' : '暂停自动发送', icon: paused ? 'send' : 'pause', run: b => this.setPaused(x, !paused, b)},
      working && x.state !== 'login_required' && {label: '立即同步', icon: 'sync', run: b => this.syncOne(x, b)},
      working && {label: x.state === 'login_required' ? '重新扫码' : '更新登录', icon: 'qr', dialog: true, run: b => this.scan(x, b)},
      admin && {label: '设运营人', icon: 'users', dialog: true, run: b => this.operatorsDialog([a.id], b, x)},
      admin && {label: '转移负责人', icon: 'swap', dialog: true, run: b => this.transferDialog([a.id], b, x)},
      (x.role === 'owner' || x.role === 'admin') && {label: '解绑', icon: 'unlink', danger: true, dialog: true, run: b => this.unbindOne(x, b)},
    ]);
  },

  /** 一个「⋯」菜单。entries：{label, icon, href} 是链接；{label, icon, run, dialog, danger} 是按钮（dialog：会开弹窗，
   * 焦点交给弹窗、关掉后回到这个按钮；不开弹窗的先把焦点放回按钮再做事）。空的项（false）略过。 */
  popMenu(anchor, label, entries) {
    const items = entries.filter(Boolean).map(en => (en.href
      ? h('a', {role: 'menuitem', class: 'mi', tabindex: '-1', href: en.href, onclick: () => closePop()}, icon(en.icon), en.label)
      : h('button', {type: 'button', role: 'menuitem', class: 'mi' + (en.danger ? ' mi--danger' : ''), tabindex: '-1',
          onclick: () => { closePop(!en.dialog); en.run(anchor); }}, icon(en.icon), en.label)));
    if (!items.length) return;
    const panel = h('div', {class: 'pop acc-pop'}, h('div', {role: 'menu', class: 'mi-list', 'aria-label': label}, items));
    // 菜单用 fixed 定位挂在页面上（挂在表格格子里会被表格外框裁掉）：
    // 贴着按钮放，下面放不下就放上面；页面滚动时跟着按钮走，按钮滚出画面就关掉
    const place = () => {
      const r = anchor.getBoundingClientRect(), w = document.documentElement.clientWidth || window.innerWidth;
      if (!anchor.isConnected || r.bottom < 0 || r.top > window.innerHeight) { closePop(); return; }
      const ph = panel.offsetHeight;
      panel.style.left = Math.round(Math.max(12, Math.min(r.right - 224, w - 236))) + 'px';
      panel.style.top = Math.round(r.bottom + 6 + ph > window.innerHeight - 8 && r.top - ph - 6 > 8 ? r.top - ph - 6 : r.bottom + 6) + 'px';
    };
    const shown = openPop(anchor, panel, {host: this.pageEl, onKey: e => arrowNav(e, items), onClose: () => {
      window.removeEventListener('scroll', place, true);
      window.removeEventListener('resize', place);
      if (this.deferred) this.render();
    }});
    if (!shown) return;
    panel.style.transform = '';
    place();
    window.addEventListener('scroll', place, true);
    window.addEventListener('resize', place);
    items[0].focus();
  },

  // ---- 列表 ----
  /** 列表。批量模式下没有「操作」列（换成最前面的勾选列），宽度不变。 */
  table(shown) {
    const cols = ['账号', '登录状态', '今日新评论', '待处理', '回复方式', '负责人／运营人', '分组', '最近同步'].concat(this.batch ? [] : ['操作']);
    return h('div', {class: 'acc-tbl-wrap'}, h('table', {class: 'tbl acc-tbl'},
      h('caption', {class: 'sr', text: '账号列表，共 ' + shown.length + ' 个'}),
      h('thead', {}, h('tr', {}, this.batch ? h('th', {scope: 'col', class: 'acc-c-pick'}, h('span', {class: 'sr', text: '选择'})) : null,
        cols.map((t, i) => h('th', {scope: 'col', class: i === 2 || i === 3 || i === 8 ? 'r' : null, text: t})))),
      h('tbody', {}, shown.map(x => this.row(x)))));
  },

  row(x) {
    const a = x.account, id = a.id, fk = 'ar' + id + '-', name = dispName(a), picked = this.picked.has(id), act = !this.batch;
    const today = x.today || {}, group = this.groupName(a.group_id);
    const state = [accStatePill(x.state)];
    if (x.state === 'attention' && a.attention) state.push(h('span', {class: 'acc-att clip2', title: a.attention, text: a.attention}));
    if (x.state === 'login_required' && a.invalid_reason) state.push(h('span', {class: 'acc-why clip2', title: a.invalid_reason, text: a.invalid_reason}));
    if (act && x.state === 'login_required') {
      state.push(withFk(btn('重新扫码', {kind: 'primary sm', icon: 'qr', aria: '重新扫码：' + name, onclick: ev => this.scan(x, ev.currentTarget)}), fk + 'scan'));
    }
    if (act && x.state === 'attention') {
      state.push(withFk(btn('恢复自动发送', {kind: 'sm', icon: 'send', aria: '恢复自动发送：' + name, onclick: ev => this.setPaused(x, false, ev.currentTarget)}), fk + 'resume'));
    }
    const who = App.isAdmin()
      ? [h('span', {}, h('span', {class: 'muted', text: '负责 '}), this.ownerText(x)), h('span', {}, h('span', {class: 'muted', text: '运营 '}), this.opText(x) || '未设置')]
      : [h('span', {text: x.role === 'owner' ? '我负责' : x.role === 'operator' ? '我运营' : '—'}), this.opText(x) ? h('span', {class: 'muted', text: '运营 ' + this.opText(x)}) : null];
    return h('tr', {class: picked ? 'is-picked' : null, onclick: this.batch ? ev => { if (!ev.target.closest('input, button, a, label')) this.togglePick(id); } : null},
      this.batch ? h('td', {class: 'acc-c-pick'}, h('input', {type: 'checkbox', class: 'check', checked: picked, dataset: {fk: fk + 'pick'}, 'aria-label': '选择「' + name + '」',
        onchange: ev => this.togglePick(id, ev.currentTarget.checked)})) : null,
      h('th', {scope: 'row'}, h('div', {class: 'who'}, h('span', {class: 'ac-av'}, avatar(name, a.avatar), platformMark(a.platform, 'xs')),
        h('div', {class: 'acc-who'}, h('b', {class: 'clip', title: name, text: name}),
          h('small', {class: 'clip', text: PLATFORM_NAME(a.platform) + (a.remark ? ' · 昵称 ' + acctName(a.nickname) : '')})))),
      h('td', {}, h('div', {class: 'acc-cell'}, state)),
      h('td', {class: 'r num', text: fmtNum(today.new || 0)}),
      h('td', {class: 'r num', text: fmtNum(x.summary ? x.summary.todo : 0)}),
      h('td', {}, h('div', {class: 'acc-cell'}, h('span', {text: MODE_NAME[x.mode] || x.mode}),
        h('small', {class: x.overrides ? 'acc-own' : 'muted', text: x.overrides ? '单独设置过' : '沿用默认'}))),
      h('td', {}, h('div', {class: 'acc-cell acc-whos'}, who)),
      h('td', {}, group ? h('span', {class: 'clip acc-grp', title: group, text: group}) : h('span', {class: 'muted', text: '未分组'})),
      h('td', {}, whenCell(this.syncedAt(x))),
      act ? h('td', {class: 'r'}, this.menuBtn(x, fk)) : null);          // 「设置」在 ⋯ 菜单第一项
  },

  togglePick(id, on) {
    if (on === undefined) on = !this.picked.has(id);
    if (on) this.picked.add(id); else this.picked.delete(id);
    this.render();
  },

  // ---- 单个号的操作 ----
  scan(x, button) { App.openScan({account: x.account, returnTo: button, operator: x.role === 'operator'}); },

  /** busy() 做事时把按钮变灰，焦点会掉到 body：做完、重画后把焦点放回同一个控件（按 data-fk 找重画后的那个）。 */
  refocus(key) {
    const active = document.activeElement;
    if (!key || (active && active !== document.body)) return;          // 焦点还在（或已在弹窗里）：不抢
    const el = this.pageEl.querySelector('[data-fk="' + CSS.escape(key) + '"]');
    if (el && !el.disabled) el.focus();
  },

  /** 单号操作的回应和总览里那一笔一样：直接换掉，不重读。 */
  replace(entry) {
    if (!this.data) return;
    const i = this.data.items.findIndex(y => y.account.id === entry.account.id);
    if (i < 0) { this.load(true); return; }
    this.data.items[i] = entry;
    this.liveSig = this.sigOf(this.data.items);
    this.render();
  },

  async setPaused(x, paused, control, key) {
    const name = dispName(x.account);
    key = key || (control && control.dataset.fk);
    let entry = null;
    await busy(control, async () => { entry = await api('POST', '/accounts/' + x.account.id + '/pause', {paused}); });
    if (!entry) return false;
    toast('「' + name + '」' + (paused ? '已暂停自动发送，同步和拟稿照常' : '已恢复自动发送'));
    this.replace(entry);
    // 「处理好了，恢复」按钮恢复后就不在了：焦点放到同一张卡的「⋯」
    this.refocus(key);
    this.refocus(key && key.replace(/[^-]+$/, 'menu'));
    return true;
  },

  async syncOne(x, control) {
    const key = control && control.dataset.fk;
    let entry = null;
    await busy(control, async () => { entry = await api('POST', '/accounts/' + x.account.id + '/sync'); });
    if (!entry) return;
    toast('「' + dispName(x.account) + '」同步好了');
    this.replace(entry);
    this.refocus(key);
  },

  remarkDialog(x, anchor) {
    const a = x.account, n = ++modalSeq;
    const input = h('input', {class: 'input', id: 'rm-' + n, maxlength: '20', autocomplete: 'off', value: a.remark || '', 'aria-describedby': 'rm-h-' + n});
    const save = btn('保存', {kind: 'primary', onclick: e => busy(e.currentTarget, async () => {
      const remark = input.value.trim();
      if (remark.length > 20) { formError(form, '备注最多 20 个字。', input); return; }
      let r;
      try { r = await api('PUT', '/accounts/' + a.id + '/remark', {remark}); } catch (err) { formError(form, err.message, input); return; }
      closeModal();
      const cur = this.find(a.id);
      if (cur) cur.account.remark = r.remark;
      toast(r.remark ? '备注改成了「' + r.remark + '」' : '已清掉备注，显示平台昵称');
      this.render();
    })});
    const form = h('form', {class: 'stack', style: 'gap:12px', novalidate: true, onsubmit: e => { e.preventDefault(); save.click(); }},
      h('p', {class: 'modal-p', text: '备注只在这个平台里显示，用来区分号（例如「一号店」）。它在' + PLATFORM_NAME(a.platform) + '上的昵称是「' + acctName(a.nickname) + '」。'}),
      h('div', {class: 'field'}, h('label', {for: input.id, text: '备注名'}), input,
        h('span', {class: 'hint', id: 'rm-h-' + n, text: '最多 20 个字。留空就是不用备注，显示平台昵称。'})),
      h('button', {type: 'submit', hidden: true, tabindex: '-1', 'aria-hidden': 'true'}));
    modal({title: '改备注', icon: 'edit', body: form, actions: [btn('取消', {onclick: () => closeModal()}), save], returnTo: anchor});
  },

  /** 设分组（单个号或批量）：选一个分组、移出分组，或者当场新建一个。 */
  groupDialog(ids, anchor, single) {
    if (!ids.length || !this.data) return;
    const groups = this.data.groups, n = ++modalSeq, names = this.nameMap(), made = new Map();
    const sel = h('select', {class: 'select', id: 'gs-' + n, 'data-focus': ''},
      h('option', {value: '', text: '选择分组…'}), groups.map(g => h('option', {value: g.id, text: g.name})),
      h('option', {value: 'none', text: '不放进分组（未分组）'}), h('option', {value: 'new', text: '＋ 新建一个分组…'}));
    const nameIn = h('input', {class: 'input', id: 'gs-new-' + n, maxlength: '20', autocomplete: 'off', placeholder: '比如：华东门店'});
    const newField = h('div', {class: 'field', hidden: true}, h('label', {for: nameIn.id, text: '新分组的名字'}), nameIn,
      h('span', {class: 'hint', text: '1 到 20 个字。分组全团队共用，团队成员都看得到组名。'}));
    sel.addEventListener('change', () => { newField.hidden = sel.value !== 'new'; if (!newField.hidden) nameIn.focus(); });
    if (single) sel.value = single.account.group_id === null || single.account.group_id === undefined ? 'none' : String(single.account.group_id);
    if (!groups.length) { sel.value = 'new'; newField.hidden = false; }
    const what = single ? '「' + dispName(single.account) + '」' : '选中的 ' + ids.length + ' 个号';
    const body = h('div', {class: 'stack', style: 'gap:14px'},
      h('p', {class: 'modal-p', text: '把' + what + '放进哪个分组？一个号只能在一个分组里，放进新分组就离开原来的分组。'}),
      h('div', {class: 'field'}, h('label', {for: sel.id, text: '分组'}), sel), newField);
    const save = btn('确定', {kind: 'primary', onclick: e => busy(e.currentTarget, async () => {
      let gid;
      if (!sel.value) { formError(body, '请选择分组。', sel); return; }
      if (sel.value === 'new') {
        const name = nameIn.value.trim();
        if (!name) { formError(body, '请填新分组的名字。', nameIn); return; }
        let g;
        try { g = await api('POST', '/groups', {name}); } catch (err) { formError(body, err.message, nameIn); return; }
        // 新组已经建好：下拉直接换成它。后面设分组就算失败，再点「确定」也不会重复新建（不会报重名）
        made.set(g.id, g.name);
        sel.insertBefore(h('option', {value: g.id, text: g.name}), sel.querySelector('option[value="none"]'));
        sel.value = String(g.id);
        newField.hidden = true;
        gid = g.id;
      } else gid = sel.value === 'none' ? null : Number(sel.value);
      let r;
      try { r = await api('POST', '/accounts/batch', {ids, action: 'group', value: gid}); } catch (err) {
        formError(body, err.message, sel);
        if (made.size) this.load(true);   // 新建的组左栏要看得到
        return;
      }
      closeModal();
      const label = gid === null ? '移出分组' : '放进分组「' + (made.get(gid) || this.groupName(gid)) + '」';
      if (single && !r.failed.length) toast('「' + dispName(single.account) + '」已' + label); else this.report(r, names, label);
      await this.load(true);
    })});
    modal({title: single ? '设分组' : '给 ' + ids.length + ' 个号设分组', icon: 'tag', body, actions: [btn('取消', {onclick: () => closeModal()}), save], returnTo: anchor});
  },

  /** 设运营人（只有管理员）。单个号：勾上谁就是谁；批量：选「加为」或「拿掉」再选人。 */
  operatorsDialog(ids, anchor, single) {
    if (!ids.length || !this.data) return;
    const me = meId(), n = ++modalSeq, names = this.nameMap();
    const people = single ? this.data.people.filter(p => p.id !== single.owner_id) : this.data.people;
    if (!people.length) { toast('还没有别的同事可以设为运营人。先在「用户」页生成邀请码，请同事注册。', 'info'); return; }
    const current = new Set(single ? single.operators || [] : []);
    const boxes = people.map(p => h('input', {type: 'checkbox', class: 'check', value: p.id, checked: current.has(p.id)}));
    const rows = people.map((p, i) => h('label', {class: 'pick-row', dataset: {name: p.name.toLowerCase()}}, boxes[i], avatar(p.name, '', 'sm'),
      h('span', {class: 'clip', text: p.name + (p.id === me ? '（我）' : '')})));
    const filter = people.length > 8 ? h('label', {class: 'search pick-search'}, icon('search'), h('input', {type: 'search', placeholder: '搜同事名字', 'aria-label': '搜同事名字',
      oninput: ev => { const q = ev.currentTarget.value.trim().toLowerCase(); rows.forEach(r => { r.hidden = !!q && !r.dataset.name.includes(q); }); }})) : null;
    const radio = (value, label, checked) => h('label', {class: 'opt-pill'}, h('input', {type: 'radio', name: 'ops-mode-' + n, value, checked}), h('span', {text: label}));
    const mode = single ? null : h('fieldset', {class: 'field inv-set'}, h('legend', {class: 'lbl', text: '要做什么'}),
      h('div', {class: 'opt-pills'}, radio('add', '加为运营人', true), radio('remove', '拿掉运营人', false)));
    const name = single ? dispName(single.account) : '';
    const body = h('div', {class: 'stack', style: 'gap:14px'},
      h('p', {class: 'modal-p', text: (single ? '「' + name + '」的运营人' : '运营人') + '能看号的评论和作品，能审核、发送、改话术和设置、重新扫码；不能解绑、转移负责人、改运营人。负责人本人不用设。'}),
      mode,
      h('div', {class: 'field'}, h('span', {class: 'lbl', id: 'ops-l-' + n, text: single ? '运营人' : '选人'}), filter,
        h('div', {class: 'pick-list', role: 'group', 'aria-labelledby': 'ops-l-' + n}, rows)));
    const save = btn('确定', {kind: 'primary', onclick: e => busy(e.currentTarget, async () => {
      const chosen = boxes.filter(b => b.checked).map(b => Number(b.value));
      if (single) {
        const added = chosen.filter(u => !current.has(u)), removed = people.filter(p => current.has(p.id) && !chosen.includes(p.id)).map(p => p.id);
        if (!added.length && !removed.length) { closeModal(); return; }
        try {
          for (const [action, value] of [['add_operators', added], ['remove_operators', removed]]) {
            if (!value.length) continue;
            const r = await api('POST', '/accounts/batch', {ids, action, value});
            if (r.failed.length) throw new ApiError(r.failed[0].error);
          }
        } catch (err) {
          // 可能加上了、却没拿掉：按服务器现在的样子重读，界面（和再点「确定」时算的增减）不停在旧的运营人上
          await this.load(true);
          const fresh = this.find(single.account.id);
          current.clear();
          ((fresh && fresh.operators) || []).forEach(u => current.add(u));
          formError(body, err.message + (fresh ? '（运营人已按服务器现在的样子刷新）' : ''));
          return;
        }
        closeModal();
        toast('「' + name + '」的运营人已更新');
      } else {
        if (!chosen.length) { formError(body, '请至少选一个人。'); return; }
        const remove = body.querySelector('input[name="ops-mode-' + n + '"]:checked').value === 'remove';
        let r;
        try { r = await api('POST', '/accounts/batch', {ids, action: remove ? 'remove_operators' : 'add_operators', value: chosen}); } catch (err) { formError(body, err.message); return; }
        closeModal();
        this.report(r, names, remove ? '拿掉运营人' : '加运营人');
      }
      await this.load(true);
    })});
    modal({title: single ? '设运营人' : '给 ' + ids.length + ' 个号设运营人', icon: 'users', body, actions: [btn('取消', {onclick: () => closeModal()}), save], returnTo: anchor});
  },

  /** 转移负责人（只有管理员）。单个号走原来的接口（会说撤回了几条回复），批量走批量接口。 */
  transferDialog(ids, anchor, single) {
    if (!ids.length || !this.data) return;
    const me = meId(), n = ++modalSeq, names = this.nameMap();
    const choices = this.data.people.filter(p => !single || p.id !== single.owner_id);
    if (!choices.length) { toast('还没有别的用户可以接手。先在「用户」页生成邀请码，请同事注册。', 'info'); return; }
    const sel = h('select', {class: 'select', id: 'xfer-' + n, 'data-focus': ''}, h('option', {value: '', text: '选择用户…'}),
      choices.map(p => h('option', {value: p.id, text: p.name + (p.id === me ? '（我）' : '')})));
    const body = h('div', {class: 'stack', style: 'gap:14px'},
      h('p', {class: 'modal-p', text: (single ? '「' + dispName(single.account) + '」现在的负责人是' + this.ownerText(single) + '。' : '')
        + '转移后，历史评论跟着号走：新的负责人能看到、能操作；原来的负责人如果不是管理员、也不是运营人，就看不到了。'}),
      h('p', {class: 'modal-p', text: '原负责人给号单独设的设置、人设、专属规则和快捷回复会清掉；号先改成「我确认后发」，已经排好的回复会撤回，等新的负责人确认后才发。运营人保留。'}),
      h('div', {class: 'field'}, h('label', {for: sel.id, text: '转给谁'}), sel));
    const go = btn('转移', {kind: 'primary', icon: 'swap', onclick: ev => busy(ev.currentTarget, async () => {
      if (!sel.value) { formError(body, '请选择要转给哪个用户。', sel); return; }
      const to = choices.find(p => String(p.id) === sel.value);
      let r;
      try {
        r = single ? await api('PUT', '/admin/accounts/' + single.account.id + '/owner', {user_id: Number(sel.value)})
          : await api('POST', '/accounts/batch', {ids, action: 'transfer', value: Number(sel.value)});
      } catch (err) { formError(body, err.message, sel); return; }
      closeModal();
      if (single) toast('已把「' + dispName(single.account) + '」转给 ' + to.name + '，改成了「我确认后发」' + (r && r.held ? '；' + r.held + ' 条排好的回复改成等确认' : ''));
      else this.report(r, names, '转给 ' + to.name);
      await this.load(true);
    })});
    modal({title: single ? '转移负责人' : '转移 ' + ids.length + ' 个号的负责人', icon: 'swap', body, actions: [btn('取消', {onclick: () => closeModal()}), go], returnTo: anchor});
  },

  async unbindOne(x, anchor) {
    const name = dispName(x.account), id = x.account.id;
    const ok = await confirmBox('解绑「' + name + '」？', '解绑后，助手不再替这个号同步和回复，保存的登录信息会删掉，它的评论、作品和记录也不再显示。这些数据不会删除，以后重新扫码绑回来就会再显示。', '解绑', true);
    if (!ok) return;
    let done = false;
    await busy(anchor, async () => { await api('DELETE', '/accounts/' + id); done = true; });
    if (!done) { this.refocus(anchor && anchor.dataset.fk); return; }
    toast('已解绑「' + name + '」');
    if (App.account === id) { await App.setAccount('all', true); return; }
    await this.load(true);
    if (this.addBtn.isConnected) this.addBtn.focus();
  },

  async unbindMany(button) {
    const ids = this.pickedIds();
    if (!ids.length) return;
    const ops = ids.filter(id => { const x = this.find(id); return x && x.role === 'operator'; }).length;
    const ok = await confirmBox('解绑 ' + ids.length + ' 个账号？', '解绑后，助手不再替这些号同步和回复，保存的登录信息会删掉，它们的评论、作品和记录也不再显示。这些数据不会删除，以后重新扫码绑回来就会再显示。'
      + (ops ? '其中 ' + ops + ' 个你只是运营人，不能解绑，会跳过。' : ''), '解绑', true);
    if (ok) await this.batchRun('unbind', null, button, '解绑');
  },

  /** 批量操作：一个请求，结果逐个列出（全部成功提示一句；有失败的弹窗列出号和原因）。 */
  async batchRun(action, value, button, what) {
    const ids = this.pickedIds();
    if (!ids.length) return;
    const names = this.nameMap(), key = button && button.dataset.fk;
    let r = null;
    await busy(button, async () => { r = await api('POST', '/accounts/batch', {ids, action, value}); });
    if (!r) { this.refocus(key); return; }
    if (action === 'unbind') r.ok.forEach(id => this.picked.delete(id));
    if (action === 'unbind' && r.ok.includes(App.account)) {      // 正看着的号被解绑：回到「全部账号」（页面会重新打开）
      await App.setAccount('all', true);
      this.report(r, names, what);
      return;
    }
    this.report(r, names, what);
    await this.load(true);
    this.refocus(key);
    this.refocus('b-all');                // 解绑后一个都没选：那个按钮变灰了，焦点放到「全选」
  },

  report(r, names, what) {
    if (!r.failed.length) { toast('已处理 ' + r.ok.length + ' 个账号（' + what + '）'); return; }
    modal({title: r.failed.length + ' 个账号没有处理成功', icon: 'alert', tone: 'amber',
      body: [h('p', {class: 'modal-p', text: (r.ok.length ? '另外 ' + r.ok.length + ' 个已经处理好了（' + what + '）。' : '一个都没有处理成功（' + what + '）。') + '没做成的号和原因：'}),
        h('ul', {class: 'fail-list'}, r.failed.map(f => h('li', {}, h('b', {text: names.get(f.id) || '账号 ' + f.id}), h('span', {text: f.error || '没有处理成功'}))))],
      actions: [btn('知道了', {kind: 'primary', onclick: () => closeModal()})]});
  },

  // ---- 分组管理 ----
  renderGroups() {
    const d = this.data;
    if (!d) {
      this.panelG.replaceChildren(h('section', {class: 'card'}, this.err
        ? empty('alert', '分组没有读出来', this.err.message, btn('重试', {icon: 'sync', onclick: () => { this.err = null; this.render(); this.load(true); }}))
        : skeleton(5)));
      return;
    }
    const admin = App.isAdmin(), me = meId(), groups = d.groups;
    const newBtn = withFk(btn('新建分组', {kind: 'primary', icon: 'plus', onclick: e => this.groupNameDialog(null, e.currentTarget)}), 'g-new');
    const intro = '全团队共用，团队成员都看得到组名；号数只算你看得到的号。' + (admin ? '上移、下移决定左栏里的顺序。' : '改名、删除只限管理员和建组的人。');
    if (!groups.length) {
      this.panelG.replaceChildren(h('section', {class: 'card'}, cardHead('jade', 'tag', '分组', intro),
        empty('tag', '还没有分组', '比如按门店、按客户、按负责的同事分。建好后，在「账号管理」里用「批量操作 › 设分组」把号放进去。', newBtn)));
      return;
    }
    const creator = g => (g.created_by === null || g.created_by === undefined ? '—' : g.created_by === me ? '我'
      : this.people.get(g.created_by) || (admin ? '已停用的用户' : '同事'));
    const rows = groups.map((g, i) => {
      const fk = 'g' + g.id + '-', acts = [];
      if (admin) {
        const up = withFk(iconBtn('chev-up', '上移：' + g.name, e => this.moveGroup(g.id, -1, e.currentTarget), 'icon-btn--sm'), fk + 'up');
        const down = withFk(iconBtn('chev', '下移：' + g.name, e => this.moveGroup(g.id, 1, e.currentTarget), 'icon-btn--sm'), fk + 'down');
        up.disabled = i === 0;
        down.disabled = i === groups.length - 1;
        acts.push(up, down);
      }
      if (g.editable) {
        acts.push(withFk(btn('改名', {kind: 'ghost sm', icon: 'edit', aria: '改名：' + g.name, onclick: e => this.groupNameDialog(g, e.currentTarget)}), fk + 'rename'),
          withFk(btn('删除', {kind: 'ghost sm', cls: 'btn--quiet-danger', icon: 'trash', aria: '删除：' + g.name, onclick: e => this.deleteGroup(g, e.currentTarget)}), fk + 'del'));
      }
      // 窄屏（<768px）一行放不下四个按钮：换成一个 ⋯ 菜单（CSS 只显示其中一种）
      const entries = [
        admin && i > 0 && {label: '上移', icon: 'chev-up', run: b => this.moveGroup(g.id, -1, b)},
        admin && i < groups.length - 1 && {label: '下移', icon: 'chev', run: b => this.moveGroup(g.id, 1, b)},
        g.editable && {label: '改名', icon: 'edit', dialog: true, run: b => this.groupNameDialog(g, b)},
        g.editable && {label: '删除', icon: 'trash', danger: true, dialog: true, run: b => this.deleteGroup(g, b)},
      ].filter(Boolean);
      const more = entries.length ? h('span', {class: 'acc-menu grp-more'}, h('button', {type: 'button', class: 'icon-btn icon-btn--sm', 'aria-label': '更多操作：' + g.name,
        title: '更多操作', 'aria-haspopup': 'menu', 'aria-expanded': 'false', dataset: {fk: fk + 'more'},
        onclick: e => this.popMenu(e.currentTarget, '分组「' + g.name + '」的操作', entries)}, icon('more'))) : null;
      return h('tr', {},
        h('th', {scope: 'row'}, h('span', {class: 'grp-n', text: g.name})),
        h('td', {}, g.accounts ? h('button', {type: 'button', class: 'link grp-go', dataset: {fk: fk + 'show'}, 'aria-label': '在账号管理里看「' + g.name + '」的 ' + g.accounts + ' 个号',
          onclick: () => this.showGroup(g.id)}, g.accounts + ' 个号') : h('span', {class: 'muted', text: '没有号'})),
        h('td', {text: creator(g)}),
        h('td', {class: 'r'}, acts.length ? [h('div', {class: 'u-acts grp-inline'}, acts), more] : h('span', {class: 'muted', text: '—', title: '只有管理员和建组的人能改'})));
    });
    const table = h('table', {class: 'tbl grp-tbl'}, h('caption', {class: 'sr', text: '分组，共 ' + groups.length + ' 个'}),
      h('thead', {}, h('tr', {}, ['名称', '号数', '建组人', '操作'].map((t, i) => h('th', {scope: 'col', class: i === 3 ? 'r' : null, text: t})))),
      h('tbody', {}, rows));
    this.panelG.replaceChildren(h('section', {class: 'card'}, cardHead('jade', 'tag', '分组', intro, newBtn), h('div', {class: 'tbl-wrap'}, table)));
  },

  showGroup(gid) {
    Object.assign(this, {group: String(gid), platform: 'all'});
    this.savePrefs();
    this.setTab('accounts');
    const to = this.gpList.querySelector('[aria-checked="true"]');
    if (to) to.focus();
  },

  groupNameDialog(g, anchor) {
    const n = ++modalSeq;
    const input = h('input', {class: 'input', id: 'gn-' + n, maxlength: '20', autocomplete: 'off', value: g ? g.name : '', 'aria-describedby': 'gn-h-' + n});
    const save = btn(g ? '保存' : '新建', {kind: 'primary', onclick: e => busy(e.currentTarget, async () => {
      const name = input.value.trim();
      if (!name) { formError(form, '请填分组名。', input); return; }
      try {
        if (g) await api('PUT', '/groups/' + g.id, {name}); else await api('POST', '/groups', {name});
      } catch (err) { formError(form, err.message, input); return; }
      closeModal();
      toast(g ? '分组改名为「' + name + '」' : '已新建分组「' + name + '」');
      await this.load(true);
    })});
    const form = h('form', {class: 'stack', style: 'gap:12px', novalidate: true, onsubmit: e => { e.preventDefault(); save.click(); }},
      h('div', {class: 'field'}, h('label', {for: input.id, text: '分组名'}), input,
        h('span', {class: 'hint', id: 'gn-h-' + n, text: '1 到 20 个字，不能和已有的分组重名。分组全团队共用，团队成员都看得到组名。'})),
      h('button', {type: 'submit', hidden: true, tabindex: '-1', 'aria-hidden': 'true'}));
    modal({title: g ? '改分组名' : '新建分组', icon: 'tag', body: form, actions: [btn('取消', {onclick: () => closeModal()}), save], returnTo: anchor});
  },

  async deleteGroup(g, button) {
    const ok = await confirmBox('删除分组「' + g.name + '」？', '删除后，组里的号会变成「未分组」，号本身、它们的评论和设置都不受影响。'
      + (g.accounts ? '你看得到的号里有 ' + g.accounts + ' 个在这个组。' : ''), '删除分组', true);
    if (!ok) return;
    let done = false;
    await busy(button, async () => { await api('DELETE', '/groups/' + g.id); done = true; });
    if (!done) { this.refocus(button && button.dataset.fk); return; }
    toast('已删除分组「' + g.name + '」，组里的号变成了未分组');
    if (this.group === String(g.id)) { this.group = 'all'; this.savePrefs(); }
    await this.load(true);
    const next = this.panelG.querySelector('[data-fk="g-new"]');
    if (next && !this.panelG.contains(document.activeElement)) next.focus();
  },

  /** 上移／下移：把调整后的整个顺序交给服务器（POST /api/groups/order {ids}）。 */
  async moveGroup(gid, dir, button) {
    const ids = this.data.groups.map(g => g.id), i = ids.indexOf(gid), j = i + dir;
    if (i < 0 || j < 0 || j >= ids.length) return;
    [ids[i], ids[j]] = [ids[j], ids[i]];
    const self = button && button.dataset.fk;
    let done = false;
    await busy(button, async () => { await api('POST', '/groups/order', {ids}); done = true; });
    if (!done) { this.refocus(self); return; }
    await this.load(true);
    toast('「' + this.groupName(gid) + '」' + (dir < 0 ? '上移' : '下移') + '了一位');
    // 焦点跟着这一组走：同方向的按钮（移到最上或最下会变灰）→ 另一个方向的按钮 → 窄屏时的 ⋯
    const key = 'g' + gid + '-';
    const to = [dir < 0 ? 'up' : 'down', dir < 0 ? 'down' : 'up', 'more']
      .map(k => this.panelG.querySelector('[data-fk="' + key + k + '"]'))
      .find(el => el && !el.disabled && el.offsetParent !== null);
    if (to) to.focus();
  },
};

// =====================================================================
// 这个号的设置：只覆盖要改的那几项，其余沿用默认
// =====================================================================

// 用页面读评论的平台（page_based）：同步卡片里写的平台名、作品叫法、每页几条（没测出每页几条的不写）。新平台加一行。
// pages／pagesUnit／pagesHint：「最多读几页」那一栏的标题、单位、说明跟别的平台不一样时才写。
const PAGE_SYNC = {
  xiaohongshu: {name: '小红书', work: '笔记', unit: '篇', perPage: 10},
  kuaishou: {name: '快手', work: '作品', unit: '个'},
  bilibili: {name: '哔哩哔哩', work: '作品', unit: '个', perPage: 20},
  // 小黑盒每次都读全所有页评论；sync.comment_pages 管的是每楼楼中楼最多展开几次（每次 10 条）
  heybox: {name: '小黑盒', work: '帖子', unit: '篇', pages: '每楼楼中楼最多展开几次', pagesUnit: '次',
    pagesHint: '评论每次都读全（一篇最多 50 页）；这里管楼中楼：每展开一次读 10 条，最多展开这么多次。'},
};
// 回复方式字段下面按平台多写的一句说明；没列到的平台不显示。新平台加一行。
const REPLY_MODE_HINT = {
  bilibili: 'B站对自动回复管得严，同样的话反复发会被禁止评论，建议先用「我确认后发」',
  heybox: '小黑盒对刷屏、营销管得严，被处罚会公开昵称，同样的话不要反复发，建议先用「我确认后发」',
};
function pageSyncText(platform) {
  const s = PAGE_SYNC[platform];
  const name = s ? s.name : '', work = s ? s.work : '作品', unit = s && s.unit ? s.unit : '个';
  return {
    title: name ? name + '同步' : '页面同步',
    interval: '每次同步都要在服务器上打开' + name + '网页，太勤容易被平台当成异常，最少 60 秒。',
    pages: s && s.pages ? s.pages : '每' + unit + work + '评论区最多读几页',
    pagesUnit: s && s.pagesUnit ? s.pagesUnit : '页',
    pagesHint: s && s.pagesHint ? s.pagesHint : (s && s.perPage ? '每页 ' + s.perPage + ' 条；' : '') + '更早的评论读不到。',
  };
}
VIEWS['account-settings'] = {
  title: '账号设置',
  nav: 'accounts',
  mount(root, params) {
    this.aid = Number(params.id);
    this.fields = null;
    this.data = null;
    this.root = h('div', {class: 'page acs'}, skeleton(8));
    root.append(this.root);
    this.load();
  },
  dirty() { return !!(this.fields && this.data) && this.hasChanges(); },

  async load() {
    try {
      this.data = await api('GET', '/accounts/' + this.aid + '/settings');
    } catch (e) {
      this.root.replaceChildren(h('section', {class: 'card'}, e.status === 404
        ? empty('users', '找不到这个账号', '它可能已经解绑，或者不是你的号。', h('a', {class: 'btn btn--primary', href: '#/accounts'}, icon('back'), '回到账号'))
        : empty('alert', '设置没有读出来', e.message, btn('重试', {icon: 'sync', onclick: () => this.load()}))));
      return;
    }
    this.render();
  },

  render(keep, personaDraft) {
    const d = this.data, eff = d.effective, ov = d.overrides || {};
    const x = App.acct(this.aid);
    const a = x ? x.account : {id: this.aid, nickname: '', platform: 'channels', avatar: ''};
    const name = acctName(a.nickname), pname = PLATFORM_NAME(a.platform);
    const mine = !x || !App.state.me || x.owner_id === App.state.me.id;
    document.title = '「' + name + '」的设置 · CraneTalk';
    this.fields = {};
    const own = path => { const [sec, key] = path.split('.'); return !!(ov[sec] && key in ov[sec]); };
    const tag = (path, label) => own(path)
      ? h('span', {class: 'ov-tag is-own'}, h('span', {text: '单独设置'}),
        h('button', {type: 'button', class: 'link', 'aria-label': '「' + label + '」恢复默认', onclick: e => this.reset([path], e.currentTarget)}, '恢复默认'))
      : h('span', {class: 'ov-tag', text: '沿用默认'});
    const field = (path, label, control, labelFor, hint, wide) => h('div', {class: 'field acs-f' + (own(path) ? ' is-own' : '') + (wide ? ' span2' : '')},
      h('div', {class: 'acs-fh'}, labelFor ? h('label', {for: labelFor, text: label}) : h('span', {class: 'lbl', id: 'acs-l-' + path.replace('.', '-'), text: label}), tag(path, label)),
      control, hint ? h('span', {class: 'hint', text: hint}) : null);
    const num = (path, label, unit, min, max, hint) => {
      const [sec, key] = path.split('.');
      const input = h('input', {class: 'input num', type: 'number', inputmode: 'numeric', min, max, id: 'acs-' + sec + '-' + key, value: eff[sec][key]});
      this.fields[path] = {el: input, kind: 'int', orig: eff[sec][key]};
      return field(path, label, h('div', {class: 'unit'}, input, h('span', {text: unit})), input.id, hint);
    };
    const toggle = (path, label, hint) => {      // 开关：和 num 一样走 field 的 labelFor，点标签文字就能切换，读屏名称也是这个标签
      const [sec, key] = path.split('.');
      const input = h('input', {type: 'checkbox', role: 'switch', id: 'acs-' + sec + '-' + key, checked: !!eff[sec][key]});
      this.fields[path] = {el: input, kind: 'bool', orig: !!eff[sec][key]};
      return field(path, label, h('label', {class: 'switch'}, input, h('i', {'aria-hidden': 'true'})), input.id, hint);
    };
    const modes = h('div', {class: 'modes', role: 'radiogroup', 'aria-labelledby': 'acs-l-reply-mode'}, Object.entries(MODE_TEXT).map(([key, [title, text]]) =>
      h('label', {class: 'mode-card'}, h('input', {type: 'radio', name: 'acs-mode', value: key, checked: eff.reply.mode === key}),
        h('b', {}, icon(key === 'review' ? 'user' : key === 'delay' ? 'clock' : 'bolt'), title), h('p', {text}))));
    this.fields['reply.mode'] = {el: modes, kind: 'radio', orig: eff.reply.mode};
    const banned = h('textarea', {class: 'textarea', rows: '3', id: 'acs-reply-banned_words', placeholder: '一行一个，或用顿号分开'});
    banned.value = (eff.reply.banned_words || []).join('、');
    this.fields['reply.banned_words'] = {el: banned, kind: 'words', orig: eff.reply.banned_words || []};

    const persona = h('textarea', {class: 'textarea', rows: '4', id: 'acs-persona', maxlength: '2000', 'aria-describedby': 'acs-persona-h'});
    persona.value = personaDraft !== undefined && personaDraft !== null ? personaDraft : d.persona;
    this.personaEl = persona;

    const pageSync = pageSyncText(d.platform);
    const card = (id, tone, ic, title, sub, ...body) => h('section', {class: 'card', id: 'acs-' + id}, cardHead(tone, ic, title, sub), ...body);
    this.rulesEl = h('div', {class: 'rules'}, skeleton(3));
    const status = x ? acctState(x) : null;
    const head = h('div', {class: 'acs-head'},
      h('a', {class: 'btn btn--ghost btn--sm acs-back', href: '#/accounts'}, icon('back'), '账号'),
      h('div', {class: 'acs-id'}, h('span', {class: 'ac-av'}, avatar(name, a.avatar, 'lg'), platformMark(a.platform, 'xs')),
        h('div', {style: 'min-width:0'}, h('h2', {class: 'clip', title: name, text: name}),
          h('p', {}, h('span', {text: pname}), status ? h('span', {class: 'pill p-' + PILL_OF[status.tone]}, icon(status.icon), status.label) : h('span', {class: 'pill p-mute', text: '已解绑'}),
            App.isAdmin() && x ? h('span', {class: 'owner-tag'}, icon('user'), mine ? '我的号' : (x.owner_name || '没有归属')) : null,
            x && a.session_saved_at ? h('span', {}, '上次扫码 ', whenCell(a.session_saved_at)) : null))),
      h('p', {class: 'acs-intro', text: '这里改的只影响「' + name + '」。标着「沿用默认」的项跟着' + (mine ? '你的默认设置' : '这个号拥有者的默认设置') + '走；改过的项标「单独设置」，点「恢复默认」就回去。'}));
    this.formEl = h('div', {class: 'stack'},
      card('persona', 'jade', 'user', '人设', '这个号用什么口吻回复',
        h('div', {class: 'field acs-f' + (d.persona_is_default ? '' : ' is-own')},
          h('div', {class: 'acs-fh'}, h('label', {for: persona.id, text: '人设与语气'}),
            d.persona_is_default ? h('span', {class: 'ov-tag', text: '沿用' + pname + '预设'})
              : h('span', {class: 'ov-tag is-own'}, h('span', {text: '已单独设置'}),
                h('button', {type: 'button', class: 'link', 'aria-label': '人设恢复预设', onclick: e => this.reset(['reply.persona'], e.currentTarget)}, '恢复预设'))),
          persona, h('span', {class: 'hint', id: 'acs-persona-h', text: '不改就用「设置 › 我的平台人设」里的' + pname + '人设。用第一人称写，2 到 2000 个字。'}))),
      card('reply', 'jade', 'send', '回复方式', '这个号的回复什么时候发出',
        field('reply.mode', '回复方式', modes, null, REPLY_MODE_HINT[d.platform] || null),
        h('div', {class: 'form-grid', style: 'margin-top:18px'},
          num('reply.delay_minutes', '延迟多久再发', '分钟', 1, 1440, '只在「延迟自动发」时有用。'),
          num('reply.auto_ratio', '自动回复比例', '%', 10, 100, '只自动回一部分评论，其余的跳过。'),
          num('reply.min_plays', '播放量门槛', '次播放', 0, 100000000, '作品播放量到了这个数才自动回复。0 表示不限。'))),
      card('content', 'jade', 'spark', '回复内容', '长度和禁用词',
        h('div', {class: 'form-grid'},
          num('reply.max_chars', '回复最多几个字', '字', 10, 300, 'AI 写长了会自动让它缩短一次。'),
          field('reply.banned_words', '禁用词', banned, banned.id, '回复里出现这些词就不发，转给你处理。'))),
      card('limits', 'jade', 'timer', '发送节奏', '这个号自己的发送上限和间隔；号登录有效就全天都会发',
        h('div', {class: 'form-grid'},
          num('limits.per_hour', '每小时最多', '条', 1, 200), num('limits.per_day', '每天最多', '条', 1, 2000),
          num('limits.min_delay_sec', '两条之间最少隔', '秒', 0, 3600), num('limits.max_delay_sec', '两条之间最多隔', '秒', 0, 3600, '每次在最少和最多之间随机取一个间隔。'))),
      d.page_based ? card('xhs-sync', 'jade', 'sync', pageSync.title, '这个号多久读一次评论、读多少',
        h('div', {class: 'form-grid'},
          num('sync.page_interval_seconds', '多久同步一次', '秒', 60, 7200, pageSync.interval),
          num('sync.comment_pages', pageSync.pages, pageSync.pagesUnit, 1, 10, pageSync.pagesHint),
          toggle('sync.reply_sub_comments', '也回楼中楼里别人的回复', '关着时，楼中楼只用来判断你回过没有；打开后，别人在楼中楼里的回复也会进评论列表。新的楼中楼最慢约 30 分钟才看得到。'))) : null,
      // 用页面读评论的平台（d.page_based）有自己的同步卡片（上面那张），这张不给
      d.page_based ? null : card('sync', 'jade', 'sync', '同步', '这个号多久去平台读一次新评论',
        h('div', {class: 'form-grid'},
          num('run.interval_seconds', '多久同步一次', '秒', 10, 7200, '越短新评论来得越快；太勤容易被平台当成异常。最少 10 秒，最多 7200 秒（2 小时）。'),
          d.sub_rows ? toggle('sync.reply_sub_comments', '也回楼中楼里别人的回复', '关着时，楼中楼只用来判断你回过没有；打开后，别人在楼中楼里的回复也会进评论列表。老作品的楼中楼抖音读不出来，那些评论照旧转给你处理。') : null)),
      card('rules', 'amber', 'tag', '这个号的关键词规则', '评论里出现关键词，就按写好的答案回；先于 AI 生效',
        h('div', {class: 'card-x-row'}, btn('新建规则', {kind: 'tint sm', icon: 'plus', onclick: () => openRuleEditor({keywords: [], answers: [], mode: 'exact'}, null,
          '这条规则存在「' + name + '」上；勾「我所有的视频号都用」就在你名下每个视频号生效。', () => this.loadRules(), this.aid)})),
        this.rulesEl));
    this.savebar = h('div', {class: 'savebar', hidden: true}, icon('edit'), h('p', {text: '「' + name + '」有改动还没保存'}),
      btn('放弃', {kind: 'ghost', onclick: () => this.render()}),
      btn('保存这个号的设置', {kind: 'primary', onclick: e => this.save(e.currentTarget)}));
    this.root.replaceChildren(head, this.formEl, this.savebar);
    if (keep) for (const [path, val] of Object.entries(keep)) fillField(this.fields[path], val);
    this.formEl.addEventListener('input', () => this.changed());
    this.formEl.addEventListener('change', () => this.changed());
    this.changed();
    this.loadRules();
  },

  async loadRules() {
    let items;
    try { items = (await api('GET', '/accounts/' + this.aid + '/rules')).items; } catch (e) {
      this.rulesEl.replaceChildren(empty('alert', '规则没有读出来', e.message, btn('重试', {icon: 'sync', onclick: () => this.loadRules()})));
      return;
    }
    this.rulesEl.replaceChildren(...(items.length ? ruleCards(items, this.aid, () => this.loadRules())
      : [h('p', {class: 'muted acs-none', text: '这个号还没有关键词规则。比如评论问「多少钱」，可以固定回「价格在主页置顶视频里」。'})]));
  },

  collect() {
    const out = {};
    for (const [path, f] of Object.entries(this.fields || {})) {
      let val;
      if (f.kind === 'int') val = f.el.value === '' ? NaN : Number(f.el.value);
      else if (f.kind === 'words') val = f.el.value.split(/[\n,，、;；]+/).map(t => t.trim()).filter(Boolean);
      else if (f.kind === 'radio') { const c = f.el.querySelector('input:checked'); val = c ? c.value : ''; }
      else if (f.kind === 'bool') val = f.el.checked;
      else val = f.el.value.trim();
      out[path] = val;
    }
    return out;
  },
  changes() {
    const v = this.collect(), overrides = {};
    for (const [path, val] of Object.entries(v)) {
      if (JSON.stringify(val) === JSON.stringify(this.fields[path].orig)) continue;
      const [sec, key] = path.split('.');
      (overrides[sec] = overrides[sec] || {})[key] = val;
    }
    const persona = this.personaEl ? this.personaEl.value.trim() : '';
    return {overrides, persona: this.personaEl && persona !== (this.data.persona || '').trim() ? persona : null};
  },
  hasChanges() { const c = this.changes(); return Object.keys(c.overrides).length > 0 || c.persona !== null; },
  changed() { if (this.savebar) this.savebar.hidden = !this.hasChanges(); },

  async save(button) {
    const c = this.changes();
    for (const sec of Object.keys(c.overrides)) for (const key of Object.keys(c.overrides[sec])) {
      if (Number.isNaN(c.overrides[sec][key])) { formError(this.formEl, '有数字没有填。', this.fields[sec + '.' + key].el); return; }
    }
    if (c.overrides.reply && c.overrides.reply.mode === 'auto'
        && !(await confirmBox('这个号切到「全自动」？', 'AI 写好的回复会直接排进发送队列，按发送节奏发出，不再等你确认；待处理里 AI 拟好的回复也一起排进去。拿不准的评论仍然转给你。', '切到全自动'))) return;
    const body = {};
    if (Object.keys(c.overrides).length) body.overrides = c.overrides;
    if (c.persona !== null) body.persona = c.persona;
    await busy(button, async () => {
      let r;
      try {
        r = await api('PUT', '/accounts/' + this.aid + '/settings', body);
      } catch (e) {
        const f = /页面同步间隔/.test(e.message) ? this.fields['sync.page_interval_seconds'] : /评论区最多读几页/.test(e.message) ? this.fields['sync.comment_pages']
          : /同步间隔/.test(e.message) ? this.fields['run.interval_seconds'] : /间隔/.test(e.message) ? this.fields['limits.max_delay_sec'] : null;
        formError(this.formEl, e.message, /人设/.test(e.message) ? this.personaEl : f ? f.el : null);
        return;
      }
      this.data = r;
      const x = App.acct(this.aid);
      toast('「' + acctName(x && x.account.nickname) + '」的设置已保存' + (r.released ? '；待处理里 ' + r.released + ' 条 AI 拟好的回复已排进发送队列' : '') + (r.held ? '；已排好的 ' + r.held + ' 条回复改成等你确认' : ''));
      this.render();
      App.refresh();
    });
  },

  /** 别处（顶栏的回复方式）改了设置：重新读一遍按新值重画。没保存的改动留着，dropped 里的项以新值为准。
   *  还在读、读不出来时不动：下次进来会重读。 */
  async reload(dropped = []) {
    if (!this.data || !this.fields) return;
    const root = this.root, aid = this.aid;
    let r;
    try { r = await api('GET', '/accounts/' + aid + '/settings'); } catch (e) { return; }
    if (Shell.view !== this || this.root !== root || this.aid !== aid || !this.fields) return;   // 等的时候换了页、换了号：不动
    const keep = this.collect(), draft = this.personaEl ? this.personaEl.value : null, before = this.data.persona;
    dropped.forEach(p => delete keep[p]);
    for (const [path, val] of Object.entries(keep)) if (JSON.stringify(val) === JSON.stringify(this.fields[path].orig)) delete keep[path];
    this.data = r;
    this.render(keep, (draft || '').trim() === (before || '').trim() ? null : draft);
    this.changed();
  },

  /** 恢复默认：马上生效（这样才知道默认值是多少），别的没保存的改动留着。 */
  async reset(paths, button) {
    const keep = this.collect();
    const draft = this.personaEl ? this.personaEl.value : null;
    await busy(button, async () => {
      const r = await api('PUT', '/accounts/' + this.aid + '/settings', {reset: paths});
      this.data = r;
      paths.forEach(p => delete keep[p]);
      for (const [path, val] of Object.entries(keep)) if (JSON.stringify(val) === JSON.stringify(this.fields[path].orig)) delete keep[path];
      this.render(keep, paths.includes('reply.persona') || (draft || '').trim() === (r.persona || '').trim() ? null : draft);
      toast(paths.includes('reply.persona') ? '人设已恢复预设' : '已恢复默认' + (r.released ? '；待处理里 ' + r.released + ' 条 AI 拟好的回复已排进发送队列' : '') + (r.held ? '；已排好的 ' + r.held + ' 条回复改成等你确认' : ''));
      App.refresh();
      const f = this.fields[paths[0]];
      const target = paths[0] === 'reply.persona' ? this.personaEl : f ? (f.kind === 'radio' ? f.el.querySelector('input:checked') : f.el) : null;
      if (target) target.focus();
    });
  },
};

// =====================================================================
// 用户与邀请码（只有管理员）
// =====================================================================

const INVITE_STATUS = {active: ['ok', 'check', '可用'], used_up: ['mute', 'check', '已用完'], expired: ['mute', 'clock', '已过期'],
                       revoked: ['err', 'x', '已作废'], pending: ['human', 'alert', '已用完 · 待核对']};

VIEWS.users = {
  title: '用户',
  mount(root) {
    this.root = root;
    this.shown = '';
    this.build();
  },
  /** 状态还没读到（首次刷新失败）、角色刚变（被设为或取消管理员）时，按最新状态重画。 */
  refresh() { if (this.who() !== this.shown) this.build(); },
  who() { return !App.state ? 'loading' : App.isAdmin() ? 'admin' : 'member'; },
  build() {
    const root = this.root;
    this.shown = this.who();
    if (this.shown === 'loading') { root.replaceChildren(h('div', {class: 'page'}, h('section', {class: 'card'}, skeleton(6)))); return; }
    if (this.shown === 'member') {
      root.replaceChildren(h('div', {class: 'page'}, h('section', {class: 'card'},
        empty('shield', '只有管理员能看这一页', '用户和邀请码由管理员管理。需要帮同事开账号，请联系管理员。'))));
      return;
    }
    this.usersEl = h('div', {class: 'card-b'}, skeleton(5));
    this.invEl = h('div', {class: 'card-b'}, skeleton(4));
    root.replaceChildren(h('div', {class: 'page users-page'},
      h('section', {class: 'card'}, cardHead('violet', 'idcard', '用户', '在这个平台注册的人。成员只看得到自己绑定的号，管理员看得到全部'), this.usersEl),
      h('section', {class: 'card', id: 'invites'}, cardHead('amber', 'ticket', '邀请码', '新同事拿邀请码在登录页注册。可以一人一码，也可以生成一个大家共用的'),
        this.inviteForm(), this.invEl)));
    this.loadUsers();
    this.loadInvites();
  },

  async loadUsers() {
    try { this.users = (await api('GET', '/admin/users')).items; } catch (e) {
      this.usersEl.replaceChildren(empty('alert', '用户没有读出来', e.message, btn('重试', {icon: 'sync', onclick: () => this.loadUsers()})));
      return;
    }
    this.renderUsers();
  },

  renderUsers() {
    const meId = App.state.me.id, now = App.now();
    const rows = this.users.map(u => {
      const name = u.display_name || u.username, self = u.id === meId, off = u.status === 'disabled', fk = 'u' + u.id + '-';
      const acts = self ? [h('span', {class: 'muted self-note', text: '这是你。改密码请用右上角的菜单'})] : [
        withFk(btn(off ? '启用' : '停用', {kind: 'ghost sm', icon: off ? 'check' : 'pause', aria: (off ? '启用：' : '停用：') + name,
          onclick: e => this.setStatus(u, off ? 'active' : 'disabled', e.currentTarget)}), fk + 'status'),
        withFk(btn(u.role === 'admin' ? '取消管理员' : '设为管理员', {kind: 'ghost sm', icon: 'shield', aria: (u.role === 'admin' ? '取消管理员：' : '设为管理员：') + name,
          onclick: e => this.setRole(u, u.role === 'admin' ? 'member' : 'admin', e.currentTarget)}), fk + 'role'),
        withFk(btn('重设密码', {kind: 'ghost sm', icon: 'key', aria: '重设密码：' + name, onclick: e => this.resetPassword(u, e.currentTarget)}), fk + 'pw'),
        withFk(btn('删除', {kind: 'ghost sm', cls: 'btn--quiet-danger', icon: 'trash', aria: '删除：' + name, onclick: e => this.deleteUser(u, e.currentTarget)}), fk + 'del')];
      // 窄屏（<768px）一行放不下四个按钮：跟分组表一样换成一个 ⋯ 菜单（CSS 只显示其中一种）
      const more = self ? null : h('span', {class: 'acc-menu u-more'}, h('button', {type: 'button', class: 'icon-btn icon-btn--sm', 'aria-label': '更多操作：' + name,
        title: '更多操作', 'aria-haspopup': 'menu', 'aria-expanded': 'false', dataset: {fk: fk + 'more'},
        onclick: e => this.popMenu(e.currentTarget, '用户「' + name + '」的操作', [
          {label: off ? '启用' : '停用', icon: off ? 'check' : 'pause', dialog: !off, run: b => this.setStatus(u, off ? 'active' : 'disabled', b)},
          {label: u.role === 'admin' ? '取消管理员' : '设为管理员', icon: 'shield', dialog: true, run: b => this.setRole(u, u.role === 'admin' ? 'member' : 'admin', b)},
          {label: '重设密码', icon: 'key', dialog: true, run: b => this.resetPassword(u, b)},
          {label: '删除', icon: 'trash', danger: true, dialog: true, run: b => this.deleteUser(u, b)}])}, icon('more')));
      return h('tr', {class: off ? 'is-off' : ''},
        h('th', {scope: 'row'}, h('div', {class: 'who'}, avatar(name, ''),
          withFk(h('button', {type: 'button', class: 'link num u-name', 'aria-label': '查看用户详情：' + u.username + (u.display_name ? '（' + u.display_name + '）' : ''),
            onclick: e => this.openUser(u, e.currentTarget), text: u.username}), fk + 'open'))),
        h('td', {}, u.display_name ? h('span', {text: u.display_name}) : h('span', {class: 'muted', text: '没填'})),
        h('td', {}, pill(u.role === 'admin' ? 'ok' : 'mute', u.role === 'admin' ? 'shield' : 'user', ROLE_NAME[u.role] || u.role)),
        h('td', {}, off ? pill('err', 'pause', '已停用') : pill('ok', 'check', '正常')),
        h('td', {}, u.accounts ? h('a', {class: 'link', href: '#/accounts', onclick: () => { VIEWS.accounts.presetOwner = String(u.id); }}, u.accounts + ' 个号')
          : h('span', {class: 'muted', text: '还没有'})),
        h('td', {}, u.last_login_at ? h('span', {class: 'num', title: fullDate(u.last_login_at) + ' ' + clock(u.last_login_at), text: ago(u.last_login_at, now)})
          : h('span', {class: 'muted', text: '从未登录'})),
        h('td', {class: 'r'}, self ? h('div', {class: 'u-acts'}, acts) : [h('div', {class: 'u-acts u-inline'}, acts), more]));
    });
    const table = h('table', {class: 'tbl ut'}, h('caption', {class: 'sr', text: '平台用户'}),
      h('thead', {}, h('tr', {}, ['用户名', '显示名称', '角色', '状态', '绑定的账号', '最近登录', '操作'].map((t, i) => h('th', {scope: 'col', class: i === 6 ? 'r' : null, text: t})))),
      h('tbody', {}, rows));
    const alone = this.users.length <= 1 ? h('p', {class: 'u-alone'}, icon('ticket'), h('span', {text: '现在只有你一个人。在下面生成一个邀请码发给同事，他们注册后会出现在这里。'})) : null;
    keepFocus(this.usersEl, () => this.usersEl.replaceChildren(...[h('div', {class: 'tbl-wrap'}, table), alone].filter(Boolean)));
  },

  /** 用户详情：资料、为什么看不到密码、名下绑定的号（来自外壳状态，管理员看得到全部号）。 */
  openUser(u, button) {
    const name = u.display_name || u.username, self = u.id === App.state.me.id, off = u.status === 'disabled', now = App.now();
    const when = ts => (ts ? fullDate(ts) + ' ' + clock(ts) + '（' + ago(ts, now) + '）' : null);
    const mine = App.accounts().filter(x => x.owner_id === u.id);
    const accts = mine.length
      ? h('ul', {class: 'u-accts'}, mine.map(x => h('li', {},
          h('div', {class: 'who'}, h('span', {class: 'ac-av'}, avatar(dispName(x.account), x.account.avatar), platformMark(x.account.platform, 'xs')),
            h('div', {style: 'min-width:0'}, h('b', {class: 'clip', title: dispName(x.account), text: dispName(x.account)}), h('small', {text: PLATFORM_NAME(x.account.platform)}))),
          accStatePill(x.state))))
      : h('p', {class: 'muted', text: '还没有绑定的号。'});
    const row = (label, value, muted) => [h('dt', {text: label}), h('dd', {class: muted ? 'muted' : null, text: value})];
    const body = h('div', {class: 'stack u-detail'},
      h('dl', {class: 'ro'},
        row('用户名', u.username), row('显示名称', u.display_name || '没填', !u.display_name),
        row('角色', ROLE_NAME[u.role] || u.role), row('状态', off ? '已停用' : '正常'),
        row('注册时间', when(u.created_at) || '—', !u.created_at), row('最近登录', when(u.last_login_at) || '从未登录', !u.last_login_at)),
      h('div', {class: 'callout callout--slate'}, icon('key'), h('div', {}, h('b', {text: '看不到原密码'}),
        h('p', {text: '系统只保存加密后的密码，谁都还原不出原文（管理员也一样）。' + (self ? '要改自己的密码，请用右上角菜单里的「修改密码」。' : 'TA 忘了密码，就点「重设密码」生成一个临时密码交给 TA。')}))),
      h('section', {class: 'u-sec'}, h('h3', {text: '绑定的号（' + mine.length + ' 个）'}), accts));
    // 主按钮是最右边的「关闭」（打开时焦点也停在它上面，回车不会误删）；其余操作交给行里对应的按钮显示忙碌状态
    const close = btn('关闭', {kind: 'primary', onclick: () => closeModal()});
    const rowBtn = k => { const b = this.usersEl.querySelector('[data-fk="u' + u.id + '-' + k + '"]'); return b && b.offsetParent ? b : button; };
    const acts = self ? [close] : [
      btn('删除用户', {kind: 'ghost', cls: 'btn--quiet-danger', icon: 'trash', onclick: () => { closeModal(); this.deleteUser(u, rowBtn('del')); }}),
      btn('重设密码', {icon: 'key', onclick: () => { closeModal(); this.resetPassword(u, rowBtn('pw')); }}),
      btn(off ? '启用' : '停用', {icon: off ? 'check' : 'pause', onclick: () => { closeModal(); this.setStatus(u, off ? 'active' : 'disabled', rowBtn('status')); }}),
      close];
    modal({title: '用户：' + name, icon: 'idcard', cls: 'u-modal', returnTo: button, body, actions: acts});
  },

  async deleteUser(u, button) {
    const name = u.display_name || u.username;
    const n = App.accounts().filter(x => x.owner_id === u.id).length;
    const what = n ? 'TA 名下的 ' + n + ' 个号会一起解绑：自动回复停下、登录清掉，以后要用得重新扫码绑定；这些号的评论、作品和记录不再显示，但不会删除。' : 'TA 名下没有绑定的号。';
    if (!(await confirmBox('删除「' + name + '」？', what + 'TA 会马上退出登录，这个用户也会从列表里去掉。删除后不能恢复。', '删除用户', true))) return;
    const at = this.users.findIndex(x => x.id === u.id);
    let r = null;
    await busy(button && button.isConnected ? button : null, async () => { r = await api('DELETE', '/admin/users/' + u.id); });
    if (!r) {                                   // 失败：红色提示由 busy 给出；焦点丢了就还给按钮
      if (button && button.isConnected && !this.usersEl.contains(document.activeElement)) button.focus();
      return;
    }
    toast('已删除「' + name + '」' + (r.unbound ? '，解绑了 ' + r.unbound + ' 个号' : ''));
    await this.loadUsers();
    App.refresh();
    // 这一行没了：焦点移到原位置的下一个用户（没有就上一个）
    const names = this.usersEl.querySelectorAll('.u-name');
    const next = names[Math.min(Math.max(at, 0), names.length - 1)];
    if (next && !this.usersEl.contains(document.activeElement)) next.focus();
  },

  /** 窄屏的 ⋯ 菜单：借用账号管理页的菜单（同一套样式和键盘操作），挂在本页上。 */
  popMenu(anchor, label, entries) { return VIEWS.accounts.popMenu.call({pageEl: this.root}, anchor, label, entries); },

  async setStatus(u, status, button) {
    const name = u.display_name || u.username;
    if (status === 'disabled' && !(await confirmBox('停用「' + name + '」？', 'TA 会马上退出登录，之后也登录不了。TA 绑定的号照常运行，你仍然能看到和管理。随时可以重新启用。', '停用', true))) return;
    await busy(button, async () => {
      await api('PUT', '/admin/users/' + u.id, {status});
      toast(status === 'disabled' ? '已停用「' + name + '」' : '已启用「' + name + '」');
      await this.loadUsers();
    });
  },

  async setRole(u, role, button) {
    const name = u.display_name || u.username;
    const ok = role === 'admin'
      ? await confirmBox('把「' + name + '」设为管理员？', '管理员能看到、操作所有人的号，还能管理用户和邀请码。', '设为管理员')
      : await confirmBox('取消「' + name + '」的管理员？', 'TA 之后只看得到自己绑定的号，也不能再管理用户和邀请码。', '取消管理员', true);
    if (!ok) return;
    await busy(button, async () => {
      await api('PUT', '/admin/users/' + u.id, {role});
      toast(role === 'admin' ? '「' + name + '」现在是管理员' : '「' + name + '」现在是成员');
      await this.loadUsers();
    });
  },

  async resetPassword(u, button) {
    const name = u.display_name || u.username;
    if (!(await confirmBox('重设「' + name + '」的密码？', '会生成一个临时密码，TA 原来的密码马上不能用了，已经登录的地方也会退出。把临时密码私下交给 TA，登录后请 TA 自己改掉。', '生成临时密码', true))) return;
    let r = null;
    await busy(button, async () => { r = await api('POST', '/admin/users/' + u.id + '/reset-password'); });
    if (!r) return;
    const copy = btn('复制', {kind: 'tint', icon: 'copy', aria: '复制临时密码', onclick: e => copyText(r.temp_password, e.currentTarget)});
    copy.setAttribute('data-focus', '');
    // 临时密码只出现这一次：点遮罩、按 Esc 都不关，免得没复制就丢了；只能点「我已复制，关闭」或右上角 ✕
    modal({title: '「' + name + '」的临时密码', icon: 'key', tone: 'amber', returnTo: button, sticky: true,
      body: h('div', {class: 'stack', style: 'gap:14px'},
        h('div', {class: 'secret'}, h('code', {class: 'secret-v', text: r.temp_password}), copy),
        h('div', {class: 'callout callout--amber'}, icon('alert'), h('div', {}, h('b', {text: '关闭后无法再查看'}),
          h('p', {text: '请现在复制，私下交给 TA。TA 用用户名 ' + u.username + ' 和这个临时密码登录后，请在右上角「修改密码」里改掉。'})))),
      actions: [btn('我已复制，关闭', {kind: 'primary', onclick: () => closeModal()})]});
  },

  // ---- 邀请码 ----
  inviteForm() {
    const code = h('input', {class: 'input num', id: 'inv-code', maxlength: '32', autocomplete: 'off', spellcheck: 'false', placeholder: '留空自动生成，例如 Team-1234', 'aria-describedby': 'inv-code-h'});
    const note = h('input', {class: 'input', id: 'inv-note', maxlength: '191', placeholder: '比如：门店新同事、合作方小王'});
    const radio = (name, value, label, checked) => h('label', {class: 'opt-pill'}, h('input', {type: 'radio', name, value, checked}), h('span', {text: label}));
    const days = h('input', {class: 'input num inv-days', type: 'number', inputmode: 'numeric', id: 'inv-days', min: '1', max: '3650', value: '7', 'aria-label': '有效天数'});
    const form = h('div', {class: 'inv-form'},
      h('div', {class: 'field'}, h('label', {for: code.id}, '自定义邀请码', h('span', {class: 'opt-note', text: '（可空）'})), code,
        h('span', {class: 'hint', id: 'inv-code-h', text: '4–32 位字母、数字、下划线或横线，注册时不分大小写。'})),
      h('div', {class: 'field'}, h('label', {for: note.id}, '备注', h('span', {class: 'opt-note', text: '（可空）'})), note,
        h('span', {class: 'hint', text: '只有管理员看得到，方便记住是给谁的。'})),
      h('fieldset', {class: 'field inv-set'}, h('legend', {class: 'lbl', text: '可以用几次'}),
        h('div', {class: 'opt-pills'}, radio('inv-uses', '1', '1 次', true), radio('inv-uses', 'none', '不限次数', false)),
        h('span', {class: 'hint', text: '大家共用一个码时选「不限次数」。'})),
      h('fieldset', {class: 'field inv-set'}, h('legend', {class: 'lbl', text: '有效期'}),
        h('div', {class: 'opt-pills'}, radio('inv-exp', 'days', '按天数', true), h('span', {class: 'unit inv-unit'}, days, h('span', {text: '天'})), radio('inv-exp', 'forever', '永久', false))));
    const done = h('div', {class: 'inv-done', role: 'status', hidden: true});
    form.addEventListener('change', () => { days.disabled = form.querySelector('input[name="inv-exp"]:checked').value === 'forever'; });
    const go = btn('生成邀请码', {kind: 'primary', icon: 'plus', onclick: e => busy(e.currentTarget, async () => {
      const body = {note: note.value.trim()};
      const c = code.value.trim();
      if (c) {
        if (!/^[A-Za-z0-9_-]{4,32}$/.test(c)) { formError(form, '自定义邀请码只能用 4–32 位字母、数字、下划线或横线。', code); return; }
        body.code = c;
      }
      body.max_uses = form.querySelector('input[name="inv-uses"]:checked').value === 'none' ? null : 1;
      if (form.querySelector('input[name="inv-exp"]:checked').value === 'forever') body.days = null;
      else {
        const n = Number(days.value);
        if (!Number.isInteger(n) || n < 1 || n > 3650) { formError(form, '有效天数请填 1 到 3650 之间的整数。', days); return; }
        body.days = n;
      }
      let r;
      try {
        r = await api('POST', '/admin/invites', body);
      } catch (err) {
        formError(form, err.message, /邀请码/.test(err.message) ? code : /备注/.test(err.message) ? note : /天数/.test(err.message) ? days : null);
        return;
      }
      formError(form, '');
      code.value = '';
      note.value = '';
      const copy = btn('复制', {kind: 'tint sm', icon: 'copy', aria: '复制邀请码 ' + r.code, onclick: ev => copyText(r.code, ev.currentTarget)});
      done.hidden = false;
      done.replaceChildren(icon('check'), h('span', {}, '已生成邀请码 ', h('b', {class: 'num', text: r.code}),
        h('small', {text: (r.max_uses === null ? '不限次数' : r.max_uses + ' 次') + ' · ' + (r.expires_at ? fullDate(r.expires_at) + ' 前有效' : '永久有效')})), copy);
      await this.loadInvites();
      copy.focus();
    })});
    return h('div', {class: 'inv-new'}, form, h('div', {class: 'inv-go'}, go), done);
  },

  async loadInvites() {
    try { this.invites = (await api('GET', '/admin/invites')).items; } catch (e) {
      this.invEl.replaceChildren(empty('alert', '邀请码没有读出来', e.message, btn('重试', {icon: 'sync', onclick: () => this.loadInvites()})));
      return;
    }
    this.renderInvites();
  },

  renderInvites() {
    const items = this.invites.slice();
    if (!items.length) {
      this.invEl.replaceChildren(h('div', {class: 'inv-empty'}, tile('amber', 'ticket'),
        h('div', {}, h('b', {text: '还没有邀请码'}), h('p', {text: '在上面填好，点「生成邀请码」。一人一码最稳妥；想让一群人用同一个码（比如 Team-1234），选「不限次数」。'}))));
      return;
    }
    const rank = s => (s === 'active' ? 0 : s === 'pending' ? 1 : 2);
    items.sort((a, b) => rank(a.status) - rank(b.status) || (b.created_at || 0) - (a.created_at || 0));
    const rows = items.map(v => {
      const [kind, ic, label] = INVITE_STATUS[v.status] || ['mute', 'dot', v.status];
      const fk = 'inv-' + v.code + '-';
      const names = v.used_by_names || [];
      return h('tr', {class: v.status === 'active' ? '' : 'is-off'},
        h('th', {scope: 'row'}, h('div', {class: 'inv-code'}, h('span', {class: 'code num', text: v.code}),
          withFk(iconBtn('copy', '复制邀请码 ' + v.code, e => copyText(v.code, e.currentTarget), 'icon-btn--sm'), fk + 'copy'))),
        h('td', {}, v.note ? h('span', {class: 'clip2', text: v.note}) : h('span', {class: 'muted', text: '—'})),
        h('td', {class: 'num'}, v.expires_at ? h('span', {title: fullDate(v.expires_at) + ' ' + clock(v.expires_at), text: fullDate(v.expires_at)}) : '永久'),
        h('td', {class: 'num', text: v.use_count + ' / ' + (v.max_uses === null || v.max_uses === undefined ? '不限' : v.max_uses)}),
        h('td', {}, names.length ? h('div', {class: 'chips'}, names.slice(0, 3).map(n => h('span', {class: 'chip', text: n})),
          names.length > 3 ? h('span', {class: 'chip', text: '等 ' + names.length + ' 人'}) : null) : h('span', {class: 'muted', text: '还没人用'}),
          v.unrecorded ? h('small', {class: 'inv-warn', text: '另有 ' + v.unrecorded + ' 次没记到是谁（多半是注册到一半出错）'}) : null),
        h('td', {}, h('span', {class: 'pill p-' + kind, title: v.status === 'pending' ? '次数用满了，但有几次没记到是谁用的；可以作废后重新生成' : null}, icon(ic), label)),
        h('td', {class: 'r'}, v.status === 'active' || v.status === 'pending'
          ? withFk(btn('作废', {kind: 'ghost sm', cls: 'btn--quiet-danger', icon: 'x', aria: '作废邀请码 ' + v.code, onclick: e => this.revoke(v, e.currentTarget)}), fk + 'revoke') : null));
    });
    const table = h('table', {class: 'tbl it'}, h('caption', {class: 'sr', text: '邀请码列表'}),
      h('thead', {}, h('tr', {}, ['邀请码', '备注', '有效期至', '已用 / 上限', '用过的人', '状态', '操作'].map((t, i) => h('th', {scope: 'col', class: i === 6 ? 'r' : null, text: t})))),
      h('tbody', {}, rows));
    keepFocus(this.invEl, () => this.invEl.replaceChildren(h('div', {class: 'tbl-wrap'}, table)));
  },

  async revoke(v, button) {
    if (!(await confirmBox('作废邀请码 ' + v.code + '？', '作废后就不能再用它注册；已经用它注册的用户不受影响。', '作废', true))) return;
    await busy(button, async () => {
      await api('DELETE', '/admin/invites/' + encodeURIComponent(v.code));
      toast('邀请码 ' + v.code + ' 已作废');
      await this.loadInvites();
      const again = this.invEl.querySelector('[data-fk="inv-' + CSS.escape(v.code) + '-copy"]');
      if (again) again.focus();
    });
  },
};

// =====================================================================
// 评论博主：电脑（小助手）、博主、评论队列
// =====================================================================

// 评论队列的分页，顺序就是流程：[key, 名称, 列哪些状态, 数量徽章的颜色（和收件箱分页同一套）]
const BL_TABS = [
  ['doing', '处理中', ['pending'], 'n-violet'],
  ['todo', '待确认', ['drafted', 'flagged'], 'n-amber'],
  ['queue', '排队发送', ['approved', 'sending'], 'n-sky'],
  ['sent', '已发出', ['sent'], 'n-jade'],
  ['failed', '失败与未确认', ['failed'], 'n-amber'],
];
/** 「处理中」每个阶段的徽章：[样式, 图标, 文字]。key 和后端 blogger_service.STAGES 一一对应（阶段由后端照真实流程算）。 */
const BL_STAGE = {
  read_wait: ['wait', 'clock', '等小助手读视频'],
  read_busy: ['wait', 'bot', '小助手正在读视频'],
  ai_look: ['wait', 'video', 'AI 正在看视频'],
  writing: ['wait', 'spark', 'AI 正在写评论'],
  blogger_off: ['human', 'pause', '博主已暂停'],
  auto_off: ['human', 'pause', '自动评论关着'],
  pc_offline: ['human', 'pause', '电脑离线'],
  pc_paused: ['human', 'pause', '电脑暂停中'],
  pc_not_ready: ['human', 'alert', '电脑还差一步'],
  read_off: ['human', 'alert', '不会读视频'],
  no_ai: ['human', 'spark', '还没有配置 AI'],
  ai_quota: ['mute', 'clock', 'AI 次数用完'],
  ai_retry: ['mute', 'clock', 'AI 暂时出错'],
};
// 进度摘要分哪几段：往前走的四个阶段，顺序就是流程（和后端 PROGRESS_STAGES 一致）；其余阶段合起来算「暂时停着」。
// 读视频这一段不叫「排队」：本页的「排队」只指排队发送
const BL_STAGE_GROUPS = [['read_wait', '等小助手读'], ['read_busy', '正在读'], ['ai_look', 'AI 看视频'], ['writing', '写评论']];
// 本页两种状态的徽章用分页的叫法（「排队发送」「已发出」）；其余照共用的 STATUS（收件箱的说法不动）
const BL_STATUS = {approved: ['wait', 'clock', '排队发送'], sent: ['ok', 'check', '已发出']};
const BL_DELETED = '已删除的博主';
const BL_UNCONFIRMED = '结果未确认：';
const BL_RISK = '风控：';                                             // 报了风控的失败评论：可能已经发出，重发前要确认
const BL_REWRITE = '这个博主只回复别人的评论，这条改成重新写回复';      // 比例 100 博主的失败一级评论重发：后端退回重写（status 'pending'）
/** 单条重发成功后的提示：后端退回重写的（status 'pending'）说明原因，改写时出错记成跳过的（'skipped'）照实说，
 *  其余照旧「已重新排队」。 */
function blRetryToast(r) {
  const st = r ? r.status : '';
  return st === 'pending' ? BL_REWRITE : st === 'skipped' ? '这条评论改成重新写回复时出错，已跳过' : '已重新排队';
}
/** 全部重发里改回重写的那一句（rewritten 条数），没有就是空串；前面接「其中」或「另有」。 */
function blRewriteNote(n) {
  return n ? n + ' 条的博主只回复别人的评论，改成重新写回复' : '';
}
const BL_INT_MAX = 2000000000;                                          // 数据库装得下的最大数（后端 LIMIT_MAX）；页面不显示，超了说「数字太大」
// 限额弹窗的几栏：没有上下限，提示是建议值。没有静默时段（评论博主全天都可以评论）
// 每栏：[键, 名称, 单位, 建议, 最小值]
const BL_LIMIT_FIELDS = [
  ['per_day', '每天最多评论', '条', '建议 20 条以内', 1],
  ['per_hour', '每小时最多评论', '条', '建议 6 条以内', 1],
  ['gap_min_sec', '两条评论最短间隔', '秒', '建议 180 秒以上', 0],
  ['gap_max_sec', '两条评论最长间隔', '秒', '建议 600 秒；不能比最短间隔短', 0],
  ['ai_per_hour', '每小时最多 AI 次数', '次', '建议 30 次以内；看一个视频、写一条评论各算 1 次', 1],
  ['material_per_hour', '每小时最多读视频', '个', '建议 60 个以内', 1],
];
const BL_LIMIT_WARN = '超过建议值越多，越容易被微信限制评论，严重时影响整个微信号。AI 次数和读视频调得越高，AI 服务越忙，大家写稿都可能变慢。';
// 抖音、B站执行者的限额弹窗不能说「微信」：换成那个平台（视频号小助手照旧）
const blLimitWarn = kind => {
  const pf = {server_douyin: '抖音', server_bilibili: 'B站', server_kuaishou: '快手', server_xiaohongshu: '小红书', server_heybox: '小黑盒'}[kind];
  return pf ? BL_LIMIT_WARN.replace('被微信限制', '被' + pf + '限制').replace('整个微信号', '整个' + pf + '号') : BL_LIMIT_WARN;
};
/** 限额弹窗填的整数哪一栏不对：返回 [键, 说明]，检查顺序和说法都和后端 PATCH /api/helpers 一样；都对返回 null。 */
function blLimitError(v) {
  if (!(v.per_day >= 1)) return ['per_day', '每天最多评论至少 1 条'];
  if (!(v.per_hour >= 1)) return ['per_hour', '每小时最多评论至少 1 条'];
  if (!(v.gap_min_sec >= 0)) return ['gap_min_sec', '两条评论的最短间隔不能小于 0 秒'];
  for (const k of ['per_day', 'per_hour', 'gap_min_sec', 'gap_max_sec', 'ai_per_hour', 'material_per_hour']) if (v[k] > BL_INT_MAX) return [k, '数字太大'];
  if (!(v.ai_per_hour >= 1)) return ['ai_per_hour', '每小时最多 AI 次数至少 1 次'];
  if (!(v.material_per_hour >= 1)) return ['material_per_hour', '每小时最多读视频至少 1 个'];
  if (!(v.gap_max_sec >= v.gap_min_sec)) return ['gap_max_sec', '最长间隔不能比最短间隔短'];
  return null;
}
const BL_NOW_POLL = 20;                                               // 立即发送：小助手空闲时最多隔这么多秒来领一次（后端 SEND_NOW_POLL）
// 已发出、没核对到的说明（后端 blogger_service.UNVERIFIED_REASON）。库里旧的评论还是旧说法，显示时换成新的
const BL_UNVERIFIED = '已发出，小助手暂时没在评论区读到（评论很多或还在审核时常见，可以到视频下看一眼）';
const BL_UNVERIFIED_OLD = '已发出，回读未看到';
// 主页上已有的视频评论多少条（后端 BACKLOG_*）：默认 20，-1 是全部，自定义 1–500
const BL_BACKLOG = {def: 20, all: -1, max: 500};
// 评论的字数不算这些（和后端 generator.comment_chars 同一套规则）：空白、Unicode 标点、波浪号 ~ ～、零宽连接符、变体选择符
const BL_UNCOUNTED = /[\t\n\v\f\r\p{Z}\p{P}~\uFF5E\u200D\uFE00-\uFE0F\u{E0100}-\u{E01EF}]/gu;
/** 评论博主的字数：去掉空白和标点后的字符数，emoji 和其他字符按 Unicode 码点各算 1 个。 */
function blChars(text) {
  return Array.from(String(text || '').replace(BL_UNCOUNTED, '')).length;
}
const blName = x => x.name || x.wx_nickname || '电脑 ' + x.id;
// 博主名字：抖音博主添加后，执行者读到主页之前没有名字，不显示原始编号
const blNick = b => b.nickname || (['douyin', 'kuaishou', 'xiaohongshu', 'heybox'].includes(b.platform) ? '正在读取博主名字…' : b.finder_username);   // B站还不会读名字：显示 mid
// 评论博主页顶部的平台分页（使用者 ：视频号、抖音、哔哩哔哩横着放）。电脑／执行者按种类归平台
const BL_PFS = [['wechat', '视频号'], ['douyin', '抖音'], ['bilibili', '哔哩哔哩'], ['kuaishou', '快手'], ['xiaohongshu', '小红书'], ['heybox', '小黑盒']];
//新加的服务器代发平台用这张表画执行者／博主的空状态、卡片头和两个添加弹窗（老平台各有一套，不动）
const BL_SERVER_PF = {
  xiaohongshu: {name: '小红书', work: '笔记', tone: 'coral', acct: '小红书号', site: '小红书网页版（www.xiaohongshu.com）',
    placeholder: 'https://www.xiaohongshu.com/user/profile/5f…', example: 'https://www.xiaohongshu.com/user/profile/5f…',
    warn: '小红书对重复、引流的评论管得严，号可能被限制评论。', sends: true, reads: '正文、图片或视频和热评'},
  heybox: {name: '小黑盒', work: '帖子', tone: 'sky', acct: '小黑盒号', site: '小黑盒网页版（www.xiaoheihe.cn）',
    placeholder: 'https://www.xiaoheihe.cn/app/user/profile/12345678', example: 'https://www.xiaoheihe.cn/app/user/profile/12345678',
    warn: '小黑盒对刷屏、引战的评论管得严，号可能被禁言。'},
};
const BL_PF_KEY = 'sph-bloggers-platform';                                  // localStorage：上次看的平台
const blPfOf = kind => !kind || kind === 'wechat_pc' ? 'wechat' : String(kind).replace(/^server_/, '');
// 「B站设置」五个参数：[字段名, 名称, 单位, 默认值, 一句话说明]（范围由后端检查）
const BL_TUNE_DEF = {check_public: true, readback_times: [5, 15, 25], page_gap_min: 3, page_gap_max: 8, max_scan_pages: 10};
const BL_TUNE_FIELDS = [
  ['check_public', '发完后核对别人看不看得见', '', '开', '发完评论后，用没登录的浏览器再看一遍，确认别人真的能看到。'],
  ['readback_times', '核对时间点', '秒', '5、15、25 秒', '发完后隔多少秒核对一次，填 1 到 5 个，每个 0 到 600 秒，用顿号隔开。'],
  ['page_gap_min', '翻页最短间隔', '秒', '3 秒', '翻博主投稿列表时每页至少停多久，0 到 600 秒。'],
  ['page_gap_max', '翻页最长间隔', '秒', '8 秒', '每页最多停多久，0 到 600 秒，不能比最短间隔短。'],
  ['max_scan_pages', '最多翻页数', '页', '10 页', '一次最多往后翻多少页投稿，1 到 50 页。']];
const blSize = n => (n / 1048576).toFixed(1) + ' MB';
const BL_NO_DL = '暂未提供，请联系管理员';
const BL_WX_NOTE = '先在「设置 → 应用」里卸载新版微信，再安装；装好后在电脑微信的「设置」里关掉自动更新（自动升级）。';
const BL_WX_GET = '已装 4.1.x 的，打开登录就行；没装的，下载安装；装着新版的，先在「设置 → 应用」里卸载再装。都要在电脑微信的「设置」里关掉自动更新（自动升级）。';

/** 队列里「素材：…」那一行的文字，不写就是 null。
 *  素材状态补栏位时默认是 wait：旧评论、h5 小助手名下的、平台不读视频时的评论都一直停在 wait。
 *  还没写稿（pending）的评论在素材没定时不显示这一行（commentRow 把关，阶段徽章已经说了在读视频）。
 *  material_used 只在 ready／fallback 时是最终结果；uploaded 时存的是小助手报的、摘要还没写，
 *  只有里面的「评论区」可信（热评上传时就存进库了，写稿已经用上）。 */
function materialLabel(c) {
  const st = c.material_status || '';
  if (!st) return null;                                              // 视频行不在（旧数据）：不写，免得说错
  const used = String(c.material_used || '').split(',').map(v => v.trim()).filter(Boolean);
  const has = k => used.includes(k);
  if (st === 'ready' || st === 'fallback') {
    const parts = [has('frames') && '画面', has('audio') && '语音', has('images') && '图片', has('music') && '背景音乐',
      has('cover') && !has('frames') && !has('images') && '封面', has('comments') && '评论区'].filter(Boolean);
    return parts.length ? parts.join(' · ') : '只有文案';
  }
  return st === 'uploaded' && has('comments') ? '评论区' : '只有文案';   // 已写稿、素材还没定：写稿时只有文案（和已存的热评）
}

/** 队列顶部那一行。p 是总览里的 progress（后端算好的各阶段条数、最早的下次看主页时间）。
 *  next_scan_at 为 null：没有电脑会去看的博主（暂停、电脑离线或总开关关着），不写时间；0 是从没看过，算到时间了。 */
function blProgressLine(p, now) {
  if (!p || !p.total) {
    const nxt = p ? p.next_scan_at : null;
    if (nxt == null) return '没有正在处理的视频';
    return '没有正在处理的视频 · ' + (nxt > now ? '下次看主页约 ' + fmtTime(nxt, now) : '博主主页到时间了，等小助手来看');
  }
  const s = p.stages || {};
  let moving = 0;
  const parts = BL_STAGE_GROUPS.map(([k, label]) => { moving += s[k] || 0; return label + ' ' + (s[k] || 0); });
  if (p.total > moving) parts.push('暂时停着 ' + (p.total - moving));
  return '处理中 ' + p.total + ' 条：' + parts.join(' · ');
}

/** 「待确认」为空时那句说明（p 是总览里的 progress）：只把往前走的四个阶段算成「AI 正在处理」，卡住的另说。
 *  没有处理中的评论就是空串。 */
function blTodoEmpty(p) {
  const total = p ? p.total || 0 : 0;
  if (!total) return '';
  const s = p.stages || {};
  const moving = BL_STAGE_GROUPS.reduce((n, [k]) => n + (s[k] || 0), 0);
  if (!moving) return '有 ' + total + ' 条评论还没写好，暂时停着，到「处理中」看原因。';
  return 'AI 正在处理 ' + moving + ' 条视频，写好后会出现在这里。' + (total > moving ? '另有 ' + (total - moving) + ' 条暂时停着。' : '');
}

/** 「排队发送」分页顶部的说明。已配对的电脑限额都一样才写数字；不一样或还没有电脑，就写通用说法。
 * 没有静默时段，全天都会发。 */
function blQueueNote(helpers, holder) {
  const who = holder || '电脑';                                               // 抖音、B站分页说「账号」
  const head = '这些评论已经确认，会按' + who + '的限额慢慢发出';
  const tail = '等不及可以点「立即发送」；还没' + (who === '电脑' ? '被小助手领走' : '发出') + '的可以「撤回」，退回待确认再改。';
  const lims = (helpers || []).filter(x => x.status === 'active').map(x => x.limits);
  const key = l => [l.per_day, l.per_hour, l.gap_min_sec, l.gap_max_sec].join(',');
  if (!lims.length || lims.some(l => key(l) !== key(lims[0]))) return head + '（每天和每小时都有上限、两条之间隔一段时间）。' + tail;
  const l = lims[0];
  const inHour = l.gap_max_sec > 3600 && l.gap_min_sec % 3600 === 0 && l.gap_max_sec % 3600 === 0;     // 超过 1 小时、整小时的说「小时」
  const inMin = !inHour && l.gap_min_sec % 60 === 0 && l.gap_max_sec % 60 === 0;
  const unit = inHour ? 3600 : inMin ? 60 : 1;
  const gap = (l.gap_min_sec === l.gap_max_sec ? String(l.gap_min_sec / unit) : l.gap_min_sec / unit + '–' + l.gap_max_sec / unit) + (inHour ? ' 小时' : inMin ? ' 分钟' : ' 秒');
  return head + '（' + ['每天最多 ' + l.per_day + ' 条', '每小时最多 ' + l.per_hour + ' 条', '两条之间隔 ' + gap].join('、') + '）。' + tail;
}

/** 评论卡片上「回复 @昵称：原评论」那一行：只有回热评（kind=reply）且知道昵称才有；原评论截到 40 字，title 放全文。 */
function blReplyLine(c) {
  if (c.kind !== 'reply' || !c.reply_nickname) return null;
  const orig = c.reply_content || '', head = '回复 @' + c.reply_nickname + '：';
  return h('small', {class: 'clip bl-c-re', title: head + orig, text: head + (orig.length > 40 ? orig.slice(0, 40) + '…' : orig)});
}

/** 博主列表里「主页上已有的视频」那一句：20 条 / 全部。 */
function blBacklogText(n) {
  return '已有视频：' + (n === BL_BACKLOG.all ? '全部' : n + ' 条');
}

/** 回复设置的默认值（同后端；旧后端没带这几个字段时按它显示）。 */
const BL_REPLY_DEF = {reply_share: 50, reply_threshold: 20, reply_people: 1, reply_gap_minutes: 10, follow_hours: 2};

/** 博主列表里回复设置那一句：只发一级评论 / 只回复别人的评论 / 按比例回复；后端有提示（reply_hint）就接在后面。 */
function blReplyText(b) {
  const v = key => Number.isInteger(b[key]) ? b[key] : BL_REPLY_DEF[key];
  const share = v('reply_share');
  const text = share === 0 ? '只发一级评论'
    : share === 100 ? '只回复别人的评论：每个视频 ' + v('reply_people') + ' 人，两条隔 ' + v('reply_gap_minutes') + ' 分钟'
    : '评论超过 ' + v('reply_threshold') + ' 条的视频 ' + share + '% 回复别人，每个视频 ' + v('reply_people') + ' 人';
  return b.reply_hint ? text + '；' + b.reply_hint : text;
}

/** 已要求立即发送、现在发得了的评论在各自电脑里排第几（id → 名次，从 1 起）。顺序和后端领取一样
 *  （blogger_store.approved_for_helper）：先要求的先发，同时要求的视频新的先发，再按 id；发不了的（有 send_hint）不排。 */
function blNowRanks(rows) {
  const byPc = new Map();
  for (const c of rows) {
    if (c.status !== 'approved' || !(c.send_now_at > 0) || c.send_hint) continue;
    if (!byPc.has(c.helper_id)) byPc.set(c.helper_id, []);
    byPc.get(c.helper_id).push(c);
  }
  const ranks = new Map();
  for (const list of byPc.values()) {
    list.sort((a, b) => a.send_now_at - b.send_now_at || b.published_at - a.published_at || a.id - b.id);
    list.forEach((c, i) => ranks.set(c.id, i + 1));
  }
  return ranks;
}

/** 立即发送排第 k 条时怎么说；busy 是这台电脑的小助手正在读视频（读完才会来领评论）；
 *  gap 是后端给的这台电脑两条之间至少隔几秒（min(20, 最短间隔)），0 就不提间隔。 */
function blNowText(k, busy, gap) {
  const text = k > 1 ? '立即发送第 ' + k + ' 条 · 前面还有 ' + (k - 1) + ' 条' + (gap > 0 ? '，每条至少隔 ' + gap + ' 秒' : '')
    : busy ? '马上发' : '马上发 · 约 ' + BL_NOW_POLL + ' 秒内发出';
  return busy ? text + ' · 小助手忙完手上的事就发' : text;
}

/** 几条评论（可能分属几台电脑）立即发送的间隔取最小的：「至少隔 N 秒」对每台都成立；没有就是 0（不提间隔）。 */
function blMinGap(rows) {
  return rows.length ? Math.min(...rows.map(c => c.now_gap || 0)) : 0;
}

/** 一条处理中评论的徽章（BL_STAGE）和时间：小助手正在读的，按 material_at 算「已读几分钟」。 */
function blStage(c, now) {
  const [kind, ic, label] = Object.prototype.hasOwnProperty.call(BL_STAGE, c.stage) ? BL_STAGE[c.stage] : ['mute', 'spark', '正在处理'];
  let time = '';
  if (c.stage === 'read_busy' && c.material_at) {
    const min = Math.floor(Math.max(0, now - c.material_at) / 60);
    time = min < 1 ? '刚开始读' : '已读 ' + min + ' 分钟';
  }
  return {kind, icon: ic, label, time};
}

VIEWS.bloggers = {
  title: '评论博主',
  mount(root) {
    this.root = root;
    this.mounted = true;
    this.tab = 'todo';
    let pf = '';
    try { pf = localStorage.getItem(BL_PF_KEY) || ''; } catch (e) { /* 不记也行 */ }
    this.pf = BL_PFS.some(x => x[0] === pf) ? pf : 'wechat';
    this.data = null;
    this.comments = null;
    this.seqO = 0;
    this.seqC = 0;
    this.dirty = false;
    this.pairing = null;
    this.aiShown = null;
    this.obWasDone = null;
    this.obOpen = true;
    this.obSeenDone = false;                                                // 这次打开页面后，步骤条是否到过「全部完成」
    this.obWasFail = false;
    this.aiEl = h('div', {class: 'bl-ai'});
    this.obEl = h('section', {class: 'card'}, h('div', {class: 'card-b'}, skeleton(3)));
    this.pcEl = h('div', {class: 'card-b'}, skeleton(5));
    this.blEl = h('div', {class: 'card-b'}, skeleton(4));
    this.qEl = h('div', {class: 'card-b'}, skeleton(4));
    this.progEl = h('p', {class: 'bl-hint bl-prog'});                       // 队列顶部常驻的进度摘要（总览读到后才有字）
    this.tabsEl = h('div', {class: 'tabs', role: 'tablist', 'aria-label': '评论队列'});
    this.tabsEl.addEventListener('keydown', e => { const to = arrowNav(e, [...this.tabsEl.querySelectorAll('.tab')], false); if (to) to.click(); });
    this.addPcBtn = withFk(btn('添加电脑', {kind: 'primary sm', icon: 'plus', onclick: e => this.addPc(e.currentTarget)}), 'bl-add-pc');
    this.addDyHelperBtn = withFk(btn('添加抖音号', {kind: 'primary sm', icon: 'plus', onclick: e => this.addDouyinHelper(e.currentTarget)}), 'bl-add-dyh');
    this.addDyBloggerBtn = withFk(btn('添加抖音博主', {kind: 'primary sm', icon: 'plus', onclick: e => this.addDouyinBlogger(e.currentTarget)}), 'bl-add-dyb');
    this.addBiHelperBtn = withFk(btn('添加 B站执行者', {kind: 'primary sm', icon: 'plus', onclick: e => this.addBilibiliHelper(e.currentTarget)}), 'bl-add-bih');
    this.addBiBloggerBtn = withFk(btn('添加 B站博主', {kind: 'primary sm', icon: 'plus', onclick: e => this.addBilibiliBlogger(e.currentTarget)}), 'bl-add-bib');
    this.addKsHelperBtn = withFk(btn('添加快手执行者', {kind: 'primary sm', icon: 'plus', onclick: e => this.addKuaishouHelper(e.currentTarget)}), 'bl-add-ksh');
    this.addKsBloggerBtn = withFk(btn('添加快手博主', {kind: 'primary sm', icon: 'plus', onclick: e => this.addKuaishouBlogger(e.currentTarget)}), 'bl-add-ksb');
    this.tune = {};                                                         // 每台 B站执行者的「B站设置」折叠状态和没保存的草稿，后台重画时不丢
    this.addBlBtn = withFk(btn('添加博主', {kind: 'primary sm', icon: 'plus', onclick: e => this.addBlogger(e.currentTarget)}), 'bl-add-bl');
    this.pfEl = h('div', {class: 'tabs bl-pfs', role: 'tablist', 'aria-label': '平台'});
    this.pfEl.addEventListener('keydown', e => { const to = arrowNav(e, [...this.pfEl.querySelectorAll('.tab')], false); if (to) to.click(); });
    this.hcEl = h('section', {class: 'card'});                              // 电脑／执行者卡片：标题和按钮随平台换
    this.blCard = h('section', {class: 'card'});
    this.qHeadEl = h('div', {});
    root.replaceChildren(h('div', {class: 'page bloggers-page bl-page'}, this.aiEl, this.pfEl, this.obEl, this.hcEl, this.blCard,
      h('section', {class: 'card'}, this.qHeadEl, this.progEl, this.tabsEl, this.qEl)));
    this.renderPfShell();
    this.renderTabs();
    this.updateAi();
    this.loadAll();
    this.timer = setInterval(() => { if (!document.hidden) this.loadAll(true); }, 10000);        // 小助手随时在上报，10 秒重读一次
  },
  unmount() {
    this.mounted = false;
    clearInterval(this.timer);
    this.timer = null;
  },
  refresh() { this.updateAi(); },

  updateAi() {
    const off = !!App.state && !!App.state.ai && !App.state.ai.configured;
    if (this.aiShown === off) return;
    this.aiShown = off;
    this.aiEl.replaceChildren(...(off ? [h('div', {class: 'callout callout--amber'}, icon('spark'), h('div', {}, h('b', {text: '还没有配置 AI，评论会等配置好后再写'})))] : []));
  },

  // ---- 平台分页 ----
  /** 当前平台的电脑／执行者（视频号＝电脑小助手，抖音＝抖音服务器执行者……）。 */
  pfHelpers() { return ((this.data && this.data.helpers) || []).filter(x => blPfOf(x.kind) === this.pf); },
  pfUnit() { return this.pf === 'wechat' ? '电脑' : '账号'; },
  pfBloggers() { return ((this.data && this.data.bloggers) || []).filter(b => (b.platform || 'wechat') === this.pf); },

  renderPf() {
    const bs = (this.data && this.data.bloggers) || [];
    keepFocus(this.pfEl, () => this.pfEl.replaceChildren(...BL_PFS.map(([key, label]) => {
      const n = bs.filter(b => (b.platform || 'wechat') === key).length;
      return h('button', {type: 'button', class: 'tab', role: 'tab', 'aria-selected': String(key === this.pf), tabindex: key === this.pf ? null : '-1', dataset: {fk: 'bl-pf-' + key},
        title: n ? label + '：' + n + ' 个博主' : null, onclick: () => this.setPf(key)}, label, n ? h('b', {text: n}) : null);
    })));
  },

  /** 随平台换的几处：步骤条（只有视频号有）、电脑／执行者卡片标题和按钮、博主卡片的「添加」按钮、队列说明。 */
  renderPfShell() {
    const pf = this.pf;
    this.renderPf();
    this.obEl.hidden = pf !== 'wechat';
    const head = {
      wechat: () => cardHead('sky', 'bot', '我的电脑', '评论是你的电脑通过电脑版微信发出的。打开「自动评论」，小助手才会开始工作', this.addPcBtn),
      douyin: () => cardHead('coral', 'bot', '抖音（服务器代发）', '用你已登录的抖音号，由平台服务器上的浏览器去别的博主的视频下发一级评论。每个视频只发一条，弹了验证码就停下等你处理', this.addDyHelperBtn),
      bilibili: () => cardHead('sky', 'bot', '哔哩哔哩（服务器代发）', '用你已登录的 B站号，由平台服务器上的浏览器替你读博主的投稿、发一级评论。自动评论默认关着；第一次发评论时请你在场，看着它发出去', this.addBiHelperBtn),
      ...Object.fromEntries(Object.entries(BL_SERVER_PF).map(([k, c]) => [k, () => cardHead(c.tone, 'bot', c.name + '（服务器代发）',
        c.sends ? '用你已登录的' + c.acct + '，由平台服务器上的浏览器替你看博主的' + c.work + '（' + c.reads + '）再写评论，你批准的按限额发出'
          : '用你已登录的' + c.acct + '，由平台服务器上的浏览器替你看博主的' + c.work + '、读热评写评论。发送功能还在核对：第一阶段只看主页、读热评、写评论，批准了也不会发出',
        btn('添加' + c.name + '执行者', {kind: 'primary sm', icon: 'plus', onclick: e => this.addServerHelper(k, e.currentTarget)}))])),
      kuaishou: () => cardHead('coral', 'bot', '快手（服务器代发）', '用你已登录的快手号，由平台服务器上的浏览器替你看博主的作品、读热评写评论，你批准的按限额发出', this.addKsHelperBtn),
    }[pf]();
    this.hcEl.replaceChildren(head, this.pcEl);
    const add = pf === 'wechat' ? this.addBlBtn : pf === 'douyin' ? this.addDyBloggerBtn : pf === 'bilibili' ? this.addBiBloggerBtn : pf === 'kuaishou' ? this.addKsBloggerBtn
      : BL_SERVER_PF[pf] ? btn('添加' + BL_SERVER_PF[pf].name + '博主', {kind: 'primary sm', icon: 'plus', onclick: e => this.addServerBlogger(pf, e.currentTarget)}) : null;
    this.blCard.replaceChildren(cardHead('violet', 'users', '博主', '博主主页上最近的视频和以后新发的视频，AI 都会写好评论放进下面的队列，新发的优先', add), this.blEl);
    this.qHeadEl.replaceChildren(cardHead('coral', 'chat', '评论队列', '确认过的评论会按' + this.pfUnit() + '的限额慢慢发出'));
  },

  setPf(key) {
    if (key === this.pf) return;
    this.pf = key;
    try { localStorage.setItem(BL_PF_KEY, key); } catch (e) { /* 不记也行 */ }
    this.renderPfShell();
    if (this.data) {                                                        // 电脑和博主已经在手上：马上换；计数和进度是上个平台的，先清掉再重读
      this.data = {...this.data, counts: null, progress: null};
      this.renderPcs();
      this.renderBloggers();
    }
    this.renderTabs();
    this.progEl.replaceChildren();
    this.dirty = false;
    this.comments = null;
    this.qEl.replaceChildren(skeleton(4));
    this.loadAll();
  },

  // ---- 读取 ----
  loadAll(quiet) { return Promise.all([this.loadOverview(quiet), this.loadComments(quiet)]); },

  async loadOverview(quiet) {
    const seq = ++this.seqO;
    let data;
    try { data = await api('GET', '/bloggers/overview?platform=' + this.pf); } catch (e) {
      if (!this.mounted || seq !== this.seqO || this.data) return;          // 已经有数据时，后台刷新失败就保持原样
      const retry = () => btn('重试', {icon: 'sync', onclick: () => this.loadOverview()});
      this.pcEl.replaceChildren(empty('alert', '电脑没有读出来', e.message, retry()));
      this.blEl.replaceChildren(empty('alert', '博主没有读出来', e.message, retry()));
      return;
    }
    if (!this.mounted || seq !== this.seqO) return;
    this.data = data;
    this.renderPf();
    this.renderOnboarding();
    this.renderPcs();
    this.renderBloggers();
    this.renderTabs();
    this.renderProgress();
    // 评论先回来时：「待确认」的空状态（提示和按钮）、「排队发送」的限额说明都靠总览，回来了就重画，不等下一次刷新
    if (this.comments && (this.tab === 'todo' && !this.comments.length || this.tab === 'queue')) this.renderQueue();
    this.pairProgress();
  },

  async loadComments(quiet) {
    const seq = ++this.seqC;
    const tab = this.tab, pf = this.pf, statuses = BL_TABS.find(t => t[0] === tab)[2];
    let rows, maxLen;
    try {
      const got = await Promise.all(statuses.map(s => api('GET', '/blog-comments?status=' + s + '&limit=100&platform=' + pf)));
      rows = got.flatMap(r => r.comments);
      maxLen = got.length ? got[0].max_len : 0;                              // 评论字数上限（标点不算），待确认的编辑框计数用
    } catch (e) {
      if (!this.mounted || seq !== this.seqC || (quiet && this.comments)) return;
      this.comments = null;
      this.qEl.replaceChildren(empty('alert', '评论没有读出来', e.message, btn('重试', {icon: 'sync', onclick: () => this.loadComments()})));
      return;
    }
    if (!this.mounted || seq !== this.seqC || tab !== this.tab || pf !== this.pf) return;
    if (quiet && this.dirty) return;                                         // 正在改文字：不要把输入冲掉
    rows.sort((a, b) => b.created_at - a.created_at);
    this.comments = rows;
    if (maxLen) this.maxLen = maxLen;
    this.renderQueue();
  },

  setTab(key) {
    if (key === this.tab) return;
    this.tab = key;
    this.dirty = false;
    this.comments = null;
    this.qEl.replaceChildren(skeleton(4));
    this.renderTabs();
    this.loadComments();
  },

  // ---- 开通自动评论 ----
  dlItem(key) { return ((this.data && this.data.downloads) || []).find(d => d.key === key); },

  /** 下载按钮（链接）；清单里没有这一项就写一句说明。direct 为真时下载小助手也不先弹「你已经下载过」（升级提示用：想升级的人就是要下载）。 */
  dlLink(key, text, fk, kind, direct) {
    const d = this.dlItem(key);
    if (!d) return h('span', {class: 'bl-hint', text: BL_NO_DL});
    const a = h('a', {class: 'btn btn--' + (kind || 'primary') + ' btn--sm', href: '/downloads/' + key, onclick: key === 'helper' && !direct ? e => this.helperWhere(e) : null}, icon('download'), text(d));
    return fk ? withFk(a, fk) : a;
  },

  /** 名下已有电脑时，点「下载小助手」先告诉使用者小助手装在哪；没有电脑、或已经开着别的弹窗（配对码只显示一次，不能被换掉）就照旧直接下载。
   *  管理员拿到的是全站的电脑，这里只列自己名下的：管理员自己没有电脑时也照旧直接下载。 */
  helperWhere(e) {
    const hs = ((this.data && this.data.helpers) || []).filter(x => x.status === 'active' && x.owner_id === meId());   // 还在等配对的不算「已经下载过」
    if (!hs.length || $('#modal-root .modal') || e.ctrlKey || e.metaKey || e.shiftKey || e.button) return;   // 新标签页、新窗口等点法交给浏览器
    e.preventDefault();
    const items = hs.map(x => h('li', {}, x.install_dir
      ? [h('b', {text: blName(x)}), '：上次运行时在 ', h('span', {text: x.install_dir})]
      : [h('b', {text: blName(x)}), '：旧版小助手没有报告位置，可以在电脑里搜索「启动小助手.cmd」']));
    const body = h('div', {class: 'stack'}, h('ul', {class: 'bl-where'}, items),
      h('p', {class: 'modal-p', text: '这是小助手上次运行时报告的位置，网站看不到你电脑里的文件，文件夹删掉了也会照旧显示。还在的话，打开里面的「启动小助手.cmd」就能启动；没有了就点「仍然下载」。'}));
    const again = h('a', {class: 'btn', href: '/downloads/helper', onclick: () => closeModal()}, icon('download'), '仍然下载');
    const ok = btn('知道了', {kind: 'primary', onclick: () => closeModal()});
    ok.setAttribute('data-focus', '');
    modal({title: '你已经下载过小助手', icon: 'bot', returnTo: e.currentTarget, body, actions: [again, ok]});
  },

  /** 第 5 步「下载微信」按钮：常驻（使用者 ：版本对了也要出现）。当前步骤用主按钮，其余用浅色（kind 'tint'）。 */
  wxDl(kind) {
    return this.dlLink('wechat', d => '下载微信 ' + d.version + '（' + blSize(d.size) + '）', 'ob-dl-wx', kind);
  },

  obStepBody(ob, s) {
    const acts = [];
    if (s.key === 'download') {
      acts.push(this.dlLink('helper', d => '下载小助手（' + d.version + ' · ' + blSize(d.size) + '）', 'ob-dl'),
        withFk(btn('添加电脑', {kind: 'primary sm', icon: 'plus', onclick: e => this.addPc(e.currentTarget)}), 'ob-add-pc'));
    }
    else if (s.key === 'bloggers') acts.push(withFk(btn('添加博主', {kind: 'primary sm', icon: 'plus', onclick: e => this.addBlogger(e.currentTarget)}), 'ob-add-bl'));
    else if (s.key === 'wechat') {                                          // 按钮常驻；说明只在版本不对、没在运行（可能根本没装）时给
      const need = s.state === 'fail' && (s.reason === 'wrong_version' || s.reason === 'not_running');
      if (need || this.dlItem('wechat')) acts.push(this.wxDl());            // 清单里没有微信：只在需要装的时候说「暂未提供」
      if (need)
        acts.push(h('p', {class: 'bl-hint', text: s.reason === 'wrong_version' ? BL_WX_NOTE : BL_WX_GET}));
    } else if (s.key === 'auto') {
      const x = this.data.helpers.find(v => v.id === ob.helper_id);
      if (x) {
        const sw = h('input', {type: 'checkbox', role: 'switch', checked: x.auto_enabled, dataset: {fk: 'ob-sw'}, 'aria-label': '「' + blName(x) + '」自动评论',
          onchange: () => this.setAuto(x.id, sw)});
        acts.push(h('label', {class: 'switch bl-sw'}, sw, h('i', {'aria-hidden': 'true'}), h('span', {text: '自动评论'})));
      }
    }
    if (s.reason === 'old_helper') acts.push(this.dlLink('helper', d => '下载新版小助手（' + d.version + ' · ' + blSize(d.size) + '）', 'ob-dl-old'));
    return [s.hint ? h('span', {class: 'bl-hint', text: s.hint}) : null, acts];
  },

  renderOnboarding() {
    const ob = this.data.onboarding;
    if (!ob) return;
    const hasFail = ob.steps.some(s => s.state === 'fail');
    let reveal = false;
    if (ob.all_done !== this.obWasDone) {
      if (ob.all_done) { this.obSeenDone = true; this.obOpen = false; }      // 刚好全部完成：收起
      else if (!this.obSeenDone) this.obOpen = true;
      this.obWasDone = ob.all_done;
    }
    if (this.obSeenDone && !ob.all_done && hasFail && !this.obWasFail) { this.obOpen = true; reveal = true; }   // 已开通后只有出现 ✗ 才自动展开；离线（○）不展开
    this.obWasFail = hasFail;
    const foldable = ob.all_done || this.obSeenDone;
    const collapsed = foldable && !this.obOpen;
    const listId = 'bl-ob-list';
    keepFocus(this.obEl, () => {
      const title = ob.all_done ? '自动评论已开通' + (ob.helper_name ? ' · ' + ob.helper_name : '') : '开通自动评论 · ' + ob.done + '/' + ob.total;
      const sub = ob.all_done ? '' : (ob.helper_name ? '正在检测：' + ob.helper_name : '还没有电脑，先从第一步开始');
      const toggle = foldable ? withFk(h('button', {type: 'button', class: 'btn btn--ghost btn--sm', 'aria-expanded': String(!collapsed), 'aria-controls': listId,
        onclick: () => { this.obOpen = !this.obOpen; this.renderOnboarding(); }}, icon('chev'), h('span', {text: collapsed ? '展开' : '收起'})), 'ob-toggle') : null;
      const upd = ob.update ? h('div', {class: 'callout callout--sky'}, icon('up'), h('div', {},
        h('b', {text: '有新版小助手'}), h('p', {text: '当前 ' + ob.update.current + '，最新 ' + ob.update.latest}),
        this.dlLink('helper', d => '下载小助手（' + d.version + ' · ' + blSize(d.size) + '）', 'ob-upd', null, true))) : null;
      const steps = h('ol', {class: 'bl-steps bl-ob', 'aria-label': '开通步骤'}, ob.steps.map((s, i) => {
        const cur = s.key === ob.current;
        const label = (i + 1) + '. ' + s.label;
        const mark = s.state === 'ok' ? pill('ok', 'check', label) : s.state === 'fail' ? pill('err', 'x', label) : pill('mute', 'dot', label);
        const li = h('li', {class: 'bl-step' + (cur ? ' bl-ob-cur' : '')}, mark,
          cur ? this.obStepBody(ob, s) : [s.state === 'fail' && s.hint ? h('span', {class: 'bl-hint', text: s.hint}) : null,
            s.key === 'wechat' && this.dlItem('wechat') ? this.wxDl('tint') : null]);   // 不是当前步骤也常驻（还没走到、已经通过）
        if (cur) li.setAttribute('aria-current', 'step');
        return li;
      }));
      const body = h('div', {class: 'card-b bl-ob-b', id: listId}, upd, steps);
      body.hidden = collapsed;
      this.obEl.replaceChildren(cardHead('jade', ob.all_done ? 'check' : 'list', title, sub, toggle), body);
    });
    if (reveal) {                                                           // 自动展开时定位到第一个 ✗
      const cur = this.obEl.querySelector('[aria-current="step"]');
      if (cur && cur.scrollIntoView) cur.scrollIntoView({block: 'nearest'});
    }
  },

  // ---- 电脑 ----
  renderPcs() {
    const hs = this.pfHelpers();
    keepFocus(this.pcEl, () => {
      if (!hs.length && this.pf === 'douyin') {
        this.pcEl.replaceChildren(empty('bot', '还没有添加抖音号', '用你在「账号」里扫码登录过的抖音号，由平台服务器替你去博主的视频下发评论。',
          btn('添加抖音号', {kind: 'primary', icon: 'plus', onclick: e => this.addDouyinHelper(e.currentTarget)})));
        return;
      }
      if (!hs.length && this.pf === 'bilibili') {
        this.pcEl.replaceChildren(empty('bot', '还没有添加 B站执行者', '用你在「账号」里登录过的 B站号，由平台服务器替你去博主的投稿下发评论。',
          btn('添加 B站执行者', {kind: 'primary', icon: 'plus', onclick: e => this.addBilibiliHelper(e.currentTarget)})));
        return;
      }
      if (!hs.length && BL_SERVER_PF[this.pf]) {
        const c = BL_SERVER_PF[this.pf], pf = this.pf;
        this.pcEl.replaceChildren(empty('bot', '还没有添加' + c.name + '执行者', '用你在「账号」里扫码登录过的' + c.acct + '，由平台服务器替你去博主的' + c.work + '下发评论。',
          btn('添加' + c.name + '执行者', {kind: 'primary', icon: 'plus', onclick: e => this.addServerHelper(pf, e.currentTarget)})));
        return;
      }
      if (!hs.length && this.pf === 'kuaishou') {
        this.pcEl.replaceChildren(empty('bot', '还没有添加快手执行者', '用你在「账号」里扫码登录过的快手号，由平台服务器替你去博主的作品下发评论。',
          btn('添加快手执行者', {kind: 'primary', icon: 'plus', onclick: e => this.addKuaishouHelper(e.currentTarget)})));
        return;
      }
      if (!hs.length) {
        this.pcEl.replaceChildren(empty('bot', '还没有添加电脑', '评论是在你自己的电脑上、通过电脑版微信发出的。先添加一台电脑，装好小助手并配对，后面的步骤就都能做了。',
          btn('添加电脑', {kind: 'primary', icon: 'plus', onclick: e => this.addPc(e.currentTarget)})));
        return;
      }
      this.pcEl.replaceChildren(h('div', {class: 'bl-pcs'}, hs.map(x => this.pcCard(x))));
    });
  },

  pcCard(x) {
    const name = x.kind === 'server_bilibili' ? 'B站服务器（号：' + blName(x) + '）' : blName(x), fk = 'pc' + x.id + '-', nameId = 'bl-pc-' + x.id, now = App.now();
    const pending = x.status !== 'active';
    const sub = pending ? [pill('wait', 'clock', '等待配对')] : [
      pill(x.online ? 'ok' : 'mute', x.online ? 'check' : 'pause', x.online ? '在线' : '离线'),
      x.wx_nickname ? h('span', {class: 'clip', title: x.wx_nickname, text: '微信：' + x.wx_nickname}) : null,
      h('span', {class: 'num', text: '近 24 小时已评 ' + x.sent_24h + ' / ' + x.limits.per_day})];
    const acts = [
      pending ? null : withFk(btn('限额', {kind: 'ghost sm', icon: 'sliders', aria: '限额：' + name, onclick: e => this.editLimits(x, e.currentTarget)}), fk + 'lim'),
      withFk(btn('移除', {kind: 'ghost sm', cls: 'btn--quiet-danger', icon: 'trash', aria: '移除：' + name, onclick: e => this.removePc(x, e.currentTarget)}), fk + 'del')];
    return h('article', {class: 'bl-pc', 'aria-labelledby': nameId},
      h('header', {class: 'bl-pc-h'},
        h('div', {class: 'bl-pc-id'}, h('h3', {class: 'bl-pc-n clip', id: nameId, title: name, text: name}), h('p', {class: 'bl-pc-sub'}, sub)),
        h('div', {class: 'bl-pc-acts'}, acts)),
      pending && x.kind === 'server_bilibili' ? h('p', {class: 'bl-note', text: '这台 B站执行者还在准备中，稍等一会儿；一直不动就移除它，重新添加。'}) : pending ? h('p', {class: 'bl-note', text: '这台电脑还没配对完成。配对码只在添加时显示一次、10 分钟内有效；没配上就移除它，重新添加一台。'}) : [this.autoRow(x, name, fk, now), this.stepList(x), x.kind === 'server_bilibili' ? this.tunePanel(x, fk) : null,
        x.kind === 'wechat_pc' && x.online && !x.material_cap ? h('div', {class: 'bl-upd'}, h('p', {class: 'bl-hint', text: '更新小助手后，AI 会先看视频再写评论'}),
          this.dlLink('helper', d => '下载新版小助手（' + d.version + ' · ' + blSize(d.size) + '）', fk + 'upd', null, true)) : null]);
  },

  /** 「B站设置」折叠区：五个参数，读 overview 里的 bilibili_tuning，保存走 PATCH /blogger/helpers/{id}/bilibili-tuning。 */
  tunePanel(x, fk) {
    const st = this.tune[x.id] || (this.tune[x.id] = {open: false, draft: null});
    const cur = st.draft || {...BL_TUNE_DEF, ...(x.bilibili_tuning || {})};
    const times = Array.isArray(cur.readback_times) ? cur.readback_times.join('、') : String(cur.readback_times);
    const box = h('div', {class: 'bl-tune-b'});
    const inputs = {};
    const pub = h('input', {type: 'checkbox', role: 'switch', checked: !!cur.check_public, id: 'bl-tune-' + x.id + '-check_public', dataset: {fk: fk + 'tune-pub'}});
    inputs.check_public = pub;
    const fields = BL_TUNE_FIELDS.map(([key, label, unit, def, hint]) => {
      const id = 'bl-tune-' + x.id + '-' + key;
      if (key === 'check_public') {
        return h('div', {class: 'field bl-tune-sw'}, h('label', {class: 'switch', for: id}, pub, h('i', {'aria-hidden': 'true'}), h('span', {text: label})),
          h('span', {class: 'hint', id: id + '-h', text: '默认：' + def + '。' + hint}));
      }
      const input = h('input', {class: 'input num', id, type: key === 'readback_times' ? 'text' : 'number', inputmode: key === 'readback_times' ? 'text' : 'numeric',
        value: key === 'readback_times' ? times : String(cur[key]), 'aria-describedby': id + '-h', dataset: {fk: fk + 'tune-' + key}});
      input.setAttribute('autocomplete', 'off');
      inputs[key] = input;
      return h('div', {class: 'field'}, h('label', {for: id, text: label}), h('span', {class: 'unit'}, input, h('span', {text: unit})),
        h('span', {class: 'hint', id: id + '-h', text: '默认：' + def + '。' + hint}));
    });
    const read = () => ({check_public: pub.checked, readback_times: inputs.readback_times.value, page_gap_min: inputs.page_gap_min.value,
      page_gap_max: inputs.page_gap_max.value, max_scan_pages: inputs.max_scan_pages.value});
    const keep = () => { st.draft = read(); };
    for (const el of Object.values(inputs)) el.addEventListener('input', keep);
    pub.addEventListener('change', keep);
    const save = withFk(btn('保存设置', {kind: 'primary sm', onclick: e => busy(e.currentTarget, async () => {
      const raw = read(), body = {check_public: raw.check_public};
      const list = String(raw.readback_times).split(/[\s,，、;；]+/).filter(Boolean).map(Number);
      if (!list.length || list.some(n => !Number.isFinite(n))) { formError(box, '「核对时间点」请填数字，用顿号或逗号隔开。', inputs.readback_times); return; }
      body.readback_times = list;
      for (const [key, label] of [['page_gap_min', '翻页最短间隔'], ['page_gap_max', '翻页最长间隔'], ['max_scan_pages', '最多翻页数']]) {
        const v = String(raw[key]).trim(), n = Number(v);
        if (v === '' || !Number.isFinite(n)) { formError(box, '「' + label + '」请填数字。', inputs[key]); return; }
        body[key] = n;
      }
      try { await api('PATCH', '/blogger/helpers/' + x.id + '/bilibili-tuning', body); } catch (err) { formError(box, err.message); return; }   // 范围由后端查，错误原样显示
      st.draft = null;
      toast('B站设置已保存');
      await this.loadOverview();
    })}), fk + 'tune-save');
    box.append(h('p', {class: 'bl-hint', text: '一般不用改，默认值就能用。改完点「保存设置」才生效。'}), h('div', {class: 'bl-fields'}, fields), h('div', {class: 'bl-tune-f'}, save));
    const det = h('details', {class: 'bl-tune'}, h('summary', {dataset: {fk: fk + 'tune'}, text: 'B站设置'}), box);
    det.open = st.open;
    det.addEventListener('toggle', () => { st.open = det.open; });
    return det;
  },

  autoRow(x, name, fk, now) {
    const sw = h('input', {type: 'checkbox', role: 'switch', checked: x.auto_enabled, dataset: {fk: fk + 'sw'}, 'aria-label': '「' + name + '」自动评论',
      onchange: () => this.setAuto(x.id, sw)});
    const bad = x.readiness.steps.find(s => !s.ok);
    let state;
    if (x.paused_until > now) {
      state = h('div', {class: 'bl-state'}, pill('err', 'pause', '已暂停 24 小时'),
        h('span', {class: 'bl-hint', text: (x.pause_reason || '小助手报告了风险') + ' · 还剩 '}),
        h('span', {class: 'num', 'data-until': x.paused_until, 'data-fmt': 'clock', text: countdown(x.paused_until - now)}),
        withFk(btn('恢复', {kind: 'tint sm', icon: 'playo', aria: '恢复：' + name, onclick: e => this.resume(x, e.currentTarget)}), fk + 'resume'));
    } else if (x.auto_enabled && bad) {
      state = h('div', {class: 'bl-state'}, pill('wait', 'alert', '还差一步：' + bad.label), bad.hint ? h('span', {class: 'bl-hint', text: bad.hint}) : null);
    } else if (x.auto_enabled) {
      state = h('div', {class: 'bl-state'}, pill('ok', 'check', '自动评论中'));
    } else {
      state = h('div', {class: 'bl-state'}, h('span', {class: 'bl-hint', text: '开关关着，不会评论。'}));
    }
    // 服务器执行者被验证拦住时，可以在网页上自己过验证
    if (String(x.kind || '').indexOf('server_') === 0 && x.readiness.steps.some(s => s.key === 'captcha' && !s.ok)) {
      state.append(withFk(btn('去处理', {kind: 'primary sm', icon: 'playo', aria: '在网页上处理「' + name + '」的验证',
        onclick: e => this.showLive(x, name, e.currentTarget)}), fk + 'live'));
    }
    return h('div', {class: 'bl-auto'}, h('label', {class: 'switch bl-sw'}, sw, h('i', {'aria-hidden': 'true'}), h('span', {text: '自动评论'})), state,
      this.proofRow(x, name, fk, now));
  },

  // 最近一次弹验证留下的证据（命中了哪一项、停在哪个页面、有没有截图）；恢复或平台重启后清掉
  proofRow(x, name, fk, now) {
    const p = x.captcha_proof;
    if (!p) return null;
    return h('div', {class: 'bl-proof'},
      h('span', {class: 'bl-hint', text: '上次弹验证 ' + fmtTime(p.at, now) + '：' + p.hit + '；页面 ' + p.where}),
      p.shot ? withFk(btn('看截图', {kind: 'ghost sm', icon: 'search', aria: '看「' + name + '」弹验证时的截图',
        onclick: e => this.showProof(x, name, e.currentTarget)}), fk + 'proof') : h('span', {class: 'bl-hint', text: '没截到图'}));
  },

  showProof(x, name, button) {
    const p = x.captcha_proof;
    const img = h('img', {class: 'bl-proof-img', alt: '「' + name + '」弹验证时服务器浏览器的画面', src: '/api/helpers/' + x.id + '/captcha-shot?at=' + p.at});
    const body = h('div', {class: 'stack'},
      h('p', {class: 'bl-hint', text: fmtTime(p.at) + ' 命中「' + p.hit + '」，停在 ' + p.where + '。这是那一刻服务器浏览器的画面，只给你和管理员看。'}),
      img);
    img.addEventListener('error', () => img.replaceWith(h('p', {class: 'bl-hint', text: '截图已经没有了（恢复后或平台重启后会清掉）'})));
    modal({title: '弹验证时的截图', icon: 'search', returnTo: button, body, actions: [btn('关闭', {onclick: () => closeModal()})]});
  },

  // 在网页里人工过验证。画面是服务器浏览器的，使用者自己在上面拖（或点）；网页只把动作原样转过去，程序自己不拖
  showLive(x, name, button) {
    const base = '/helpers/' + x.id;
    const img = h('img', {class: 'bl-live-img', alt: '「' + name + '」服务器浏览器现在的画面', draggable: 'false'});
    const status = h('p', {class: 'bl-hint', role: 'status', 'aria-live': 'polite', text: '正在打开服务器浏览器…'});
    let size = {width: 0, height: 0}, seen = null, track = null, t0 = 0, sending = false, timer = 0;
    const show = r => {
      img.src = r.image;
      size = {width: r.width, height: r.height};
      seen = r.page;
      status.textContent = r.moved ? '画面刚变了（页面重新打开或换了一页），你这次的动作没有转过去，请看新画面再拖一次。'
        : r.captcha ? '验证还在：在画面上像平时一样按住拖动滑块（或点验证图），别太快。'
        : '验证已经不见了，点「完成」继续评论。';
    };
    const tick = async () => {
      timer = 0;
      if (!img.isConnected) return;
      if (!track && !sending) {
        try { show(await api('GET', base + '/captcha-live')); } catch (err) { status.textContent = err.message; }
      }
      if (img.isConnected) timer = setTimeout(tick, 1500);
    };
    const at = e => {
      const r = img.getBoundingClientRect();
      const clamp = (v, max) => Math.max(0, Math.min(max, Math.round(v)));
      return {x: clamp((e.clientX - r.left) / r.width * size.width, size.width),
              y: clamp((e.clientY - r.top) / r.height * size.height, size.height), t: Math.round(performance.now() - t0)};
    };
    img.addEventListener('pointerdown', e => {
      if (!size.width || sending) return;
      e.preventDefault();
      img.setPointerCapture(e.pointerId);
      t0 = performance.now();
      track = [at(e)];
    });
    img.addEventListener('pointermove', e => {
      if (!track) return;
      const p = at(e);
      if (track.length < 399 && p.t <= 14500) track.push(p);   // 后端上限 400 个点、15 秒
    });
    img.addEventListener('pointercancel', () => { track = null; });
    img.addEventListener('pointerup', async e => {
      if (!track) return;
      const end = at(e);
      if (end.t <= 14500) track.push(end);
      const first = track[0];
      const still = track.every(p => Math.abs(p.x - first.x) <= 3 && Math.abs(p.y - first.y) <= 3);
      const points = still ? [first] : track;                   // 没怎么动＝点一下
      track = null;
      sending = true;
      status.textContent = '正在把你的动作转给服务器浏览器…';
      try { show(await api('POST', base + '/captcha-drag', {points, page: seen})); } catch (err) { status.textContent = err.message; }
      sending = false;
    });
    const done = btn('完成', {kind: 'primary', onclick: e => busy(e.currentTarget, async () => {
      try { await api('POST', base + '/captcha-done'); } catch (err) { status.textContent = err.message; return; }
      closeModal();
      toast('验证已经过了，继续评论');
      await this.loadOverview();
    })});
    const body = h('div', {class: 'stack'},
      h('p', {class: 'bl-hint', text: '下面是服务器上那个浏览器现在的画面（每 1.5 秒刷新），只给你和管理员看。'
        + '在画面上按住拖动＝拖滑块，点一下＝点击；手机上用手指拖也行。过不了可以多试几次，或者先关掉，过一会儿再来。'}),
      img, status);
    modal({title: '处理验证：' + name, icon: 'playo', wide: true, returnTo: button, body,
      actions: [btn('关闭', {onclick: () => closeModal()}), done], onClose: () => { if (timer) clearTimeout(timer); }});
    tick();
  },

  stepList(x) {
    return h('ul', {class: 'bl-steps', 'aria-label': '开始前的检查'}, x.readiness.steps.map(s => h('li', {class: 'bl-step'},
      pill(s.ok ? 'ok' : 'err', s.ok ? 'check' : 'x', s.label), s.ok ? null : h('span', {class: 'bl-hint', text: s.hint}))));
  },

  async setAuto(id, sw) {
    const want = sw.checked;
    sw.disabled = true;
    let r;
    try { r = await api('POST', '/helpers/' + id + '/auto', {enabled: want}); } catch (e) {
      toast(e.message, 'err');
      if (sw.isConnected) { sw.checked = !want; sw.disabled = false; }
      return;
    }
    const cur = this.data && this.data.helpers.find(x => x.id === id);
    if (cur) { cur.auto_enabled = r.auto_enabled; cur.readiness = r; this.renderPcs(); this.loadOverview(true); }
    toast(want ? '自动评论已打开' : '自动评论已关闭');
  },

  async resume(x, button) {
    await busy(button, async () => {
      await api('POST', '/helpers/' + x.id + '/resume');
      toast('已恢复');
      await this.loadOverview();
    });
  },

  async removePc(x, button) {
    const name = blName(x);
    if (!(await confirmBox('移除「' + name + '」？', '小助手马上掉线，要用得重新添加并配对。排着队还没发的评论会退回待确认；这台电脑上的博主会保留，可以换到别的电脑。', '移除', true))) return;
    await busy(button, async () => {
      await api('DELETE', '/helpers/' + x.id);
      toast('已移除「' + name + '」');
      await this.loadAll();
    });
    if (!this.pcEl.contains(document.activeElement)) { const first = this.pcEl.querySelector('button, input'); if (first) first.focus({preventScroll: true}); }   // 只还焦点，不滚动页面（同 core.js keepFocus）
  },

  // ---- 添加电脑 ----
  addPc(button) {
    const name = h('input', {class: 'input', id: 'bl-pc-name', maxlength: '60', autocomplete: 'off', placeholder: '比如：办公室电脑', 'aria-describedby': 'bl-pc-name-h'});
    const form = h('div', {class: 'stack bl-form'},
      h('div', {class: 'field'}, h('label', {for: name.id}, '电脑名称', h('span', {class: 'opt-note', text: '（可空）'})), name,
        h('span', {class: 'hint', id: 'bl-pc-name-h', text: '用来区分几台电脑，只有你自己看得到。'})));
    const go = btn('生成配对码', {kind: 'primary', icon: 'key', onclick: e => busy(e.currentTarget, async () => {
      let r;
      try { r = await api('POST', '/helpers', {name: name.value.trim()}); } catch (err) { formError(form, err.message, name); return; }
      formError(form, '');
      this.showCode(r, name.value.trim(), button);
      this.loadOverview();
    })});
    name.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); go.click(); } });
    modal({title: '添加电脑', icon: 'bot', returnTo: button, body: form, actions: [btn('取消', {onclick: () => closeModal()}), go]});
  },

  /** 配对码只出现这一次：点遮罩、按 Esc 都不关，只能点「关闭」或 ✕。 */
  showCode(r, name, button) {
    const copy = btn('复制', {kind: 'tint', icon: 'copy', aria: '复制配对码', onclick: e => copyText(r.code, e.currentTarget)});
    copy.setAttribute('data-focus', '');
    const status = h('p', {class: 'bl-hint', role: 'status', text: '等小助手连上来…'});
    this.pairing = {id: r.helper_id, status, done: false};
    const body = h('div', {class: 'stack bl-pair'},
      h('div', {class: 'secret'}, h('code', {class: 'secret-v', text: r.code}), copy),
      h('p', {class: 'bl-hint'}, '配对码只显示这一次，还剩 ', h('span', {class: 'num', 'data-until': r.expires_at, 'data-fmt': 'clock', text: countdown(r.expires_at - App.now())}), ' 失效；用过一次就作废。'),
      h('ol', {class: 'bl-ol'},
        h('li', {}, h('b', {text: '下载小助手'}), '：', this.dlLink('helper', d => '下载小助手（' + d.version + ' · ' + blSize(d.size) + '）'),
          h('span', {text: (this.dlItem('helper') ? '，解压' : '。拿到后解压') + '到要发评论的那台电脑上（路径尽量短）。'})),
        h('li', {}, h('b', {text: '配对'}), h('span', {}, '：双击「配对.cmd」，输入平台地址 ', h('code', {class: 'num', text: location.origin}), ' 和上面的配对码。')),
        h('li', {}, h('b', {text: '准备环境'}), h('span', {text: '：双击「准备环境.cmd」，在弹出的窗口里点「是」。'})),
        h('li', {}, h('b', {text: '启动'}), h('span', {text: '：双击「启动小助手.cmd」，在弹出的窗口里点「是」。小助手启动后再打开电脑微信里的视频号（已经开着的视频号窗口要关掉重开），点开任意一个视频的评论区，窗口保持开着。'})),
        h('li', {}, h('b', {text: '开始'}), h('span', {text: '：配对成功后，在这个页面打开这台电脑的「自动评论」开关，再添加博主。'}))),
      status);
    modal({title: (name ? '「' + name + '」' : '这台电脑') + '的配对码', icon: 'key', tone: 'amber', returnTo: button, sticky: true, body,
      onClose: () => { this.pairing = null; if (this.mounted) this.loadOverview(); },
      actions: [btn('关闭', {kind: 'primary', onclick: () => closeModal()})]});
  },

  pairProgress() {
    const p = this.pairing;
    if (!p || p.done) return;
    const x = this.data.helpers.find(v => v.id === p.id);
    if (x && x.status === 'active') { p.done = true; p.status.replaceChildren(icon('check'), '已配对成功，可以关闭这个窗口了。'); }
  },

  // ---- 限额 ----
  editLimits(x, button) {
    const name = blName(x), inputs = {};
    const form = h('div', {class: 'stack bl-form'});
    const grid = h('div', {class: 'bl-fields'}, BL_LIMIT_FIELDS.map(([key, label, unit, hint, min]) => {
      const input = h('input', {class: 'input num', id: 'bl-lim-' + key, type: 'number', inputmode: 'numeric', min: String(min),
        value: String(x.limits[key]), 'aria-describedby': 'bl-lim-' + key + '-h'});
      inputs[key] = input;
      return h('div', {class: 'field'}, h('label', {for: input.id, text: label}), h('span', {class: 'unit'}, input, h('span', {text: unit})),
        h('span', {class: 'hint', id: input.id + '-h', text: hint}));
    }));
    form.append(grid, h('div', {class: 'callout callout--amber'}, icon('alert'), h('p', {text: blLimitWarn(x.kind)})));    // 四栏下面、按钮上面
    const save = btn('保存', {kind: 'primary', onclick: e => busy(e.currentTarget, async () => {
      const body = {};
      for (const [key, label] of BL_LIMIT_FIELDS) {
        const n = Number(inputs[key].value);
        if (inputs[key].value.trim() === '' || !Number.isInteger(n)) { formError(form, '「' + label + '」请填整数。', inputs[key]); return; }
        body[key] = n;
      }
      const bad = blLimitError(body);                                        // 范围在前端先查，错误标到那一栏（说法同后端）
      if (bad) { formError(form, bad[1], inputs[bad[0]]); return; }
      try { await api('PATCH', '/helpers/' + x.id, body); } catch (err) { formError(form, err.message); return; }
      closeModal();
      toast('「' + name + '」的限额已保存');
      await this.loadOverview();
    })});
    modal({title: '「' + name + '」的限额', icon: 'sliders', returnTo: button, wide: true, body: form, actions: [btn('取消', {onclick: () => closeModal()}), save]});
  },

  // ---- 博主 ----
  renderBloggers() {
    const bs = this.pfBloggers(), hs = this.data.helpers;
    const live = this.pfHelpers().filter(x => x.status === 'active');
    keepFocus(this.blEl, () => {
      if (!bs.length && this.pf === 'douyin') {
        this.blEl.replaceChildren(empty('users', '还没有添加抖音博主', live.length
          ? '在抖音网页版打开博主的主页，复制网址，再点「添加抖音博主」。'
          : '先在上面添加抖音号，然后就能添加抖音博主了。',
        live.length ? btn('添加抖音博主', {kind: 'primary', icon: 'plus', onclick: e => this.addDouyinBlogger(e.currentTarget)}) : null));
        return;
      }
      if (!bs.length && this.pf === 'bilibili') {
        this.blEl.replaceChildren(empty('users', '还没有添加 B站博主', live.length
          ? '在 B站打开博主的空间页，复制网址（形如 https://space.bilibili.com/数字），再点「添加 B站博主」。'
          : '先在上面添加 B站执行者，然后就能添加 B站博主了。',
        live.length ? btn('添加 B站博主', {kind: 'primary', icon: 'plus', onclick: e => this.addBilibiliBlogger(e.currentTarget)}) : null));
        return;
      }
      if (!bs.length && BL_SERVER_PF[this.pf]) {
        const c = BL_SERVER_PF[this.pf], pf = this.pf;
        this.blEl.replaceChildren(empty('users', '还没有添加' + c.name + '博主', live.length
          ? '在' + c.site + '打开博主的主页，复制网址（形如 ' + c.example + '），再点「添加' + c.name + '博主」。'
          : '先在上面添加' + c.name + '执行者，然后就能添加' + c.name + '博主了。',
        live.length ? btn('添加' + c.name + '博主', {kind: 'primary', icon: 'plus', onclick: e => this.addServerBlogger(pf, e.currentTarget)}) : null));
        return;
      }
      if (!bs.length && this.pf === 'kuaishou') {
        this.blEl.replaceChildren(empty('users', '还没有添加快手博主', live.length
          ? '在快手网页版打开博主的主页，复制网址（形如 https://www.kuaishou.com/profile/3x…），再点「添加快手博主」。'
          : '先在上面添加快手执行者，然后就能添加快手博主了。',
        live.length ? btn('添加快手博主', {kind: 'primary', icon: 'plus', onclick: e => this.addKuaishouBlogger(e.currentTarget)}) : null));
        return;
      }
      if (!bs.length) {
        this.blEl.replaceChildren(empty('users', '还没有添加博主', live.length
          ? '先在电脑微信里打开博主的主页，再点「添加博主」。'
          : '先在上面添加电脑并配对完成，然后就能添加博主了。',
        live.length ? btn('添加博主', {kind: 'primary', icon: 'plus', onclick: e => this.addBlogger(e.currentTarget)}) : null));
        return;
      }
      const byId = new Map(hs.map(x => [x.id, x]));
      const now = App.now();
      const rows = bs.map(b => {
        const fk = 'bl' + b.id + '-', pc = byId.get(b.helper_id), nick = blNick(b);
        const sw = h('input', {type: 'checkbox', role: 'switch', checked: b.auto_send, dataset: {fk: fk + 'sw'}, 'aria-label': '「' + nick + '」自动发送', onchange: () => this.setSend(b.id, sw)});
        const skip = h('input', {type: 'checkbox', role: 'switch', checked: b.skip_commented, dataset: {fk: fk + 'skip'}, 'aria-label': '「' + nick + '」跳过已评论的视频', onchange: () => this.setSkip(b.id, skip)});
        const menu = h('span', {class: 'acc-menu bl-more'}, h('button', {type: 'button', class: 'icon-btn icon-btn--sm', 'aria-label': '更多操作：' + nick, title: '更多操作',
          'aria-haspopup': 'menu', 'aria-expanded': 'false', dataset: {fk: fk + 'more'},
          onclick: e => this.popMenu(e.currentTarget, '博主「' + nick + '」的操作', [
            {label: '编辑要求', icon: 'edit', dialog: true, run: a => this.editBlogger(b, a)},
            {label: b.enabled ? '暂停' : '恢复', icon: b.enabled ? 'pause' : 'playo', run: a => this.setEnabled(b, a)},
            {label: '删除', icon: 'trash', danger: true, dialog: true, run: a => this.removeBlogger(b, a)}])}, icon('more')));
        return h('tr', {class: b.enabled ? '' : 'is-off'},
          h('th', {scope: 'row'}, h('div', {class: 'who'}, h('div', {style: 'min-width:0'}, h('b', {class: 'clip', title: nick, text: nick}),
            h('small', {text: blBacklogText(b.backlog), title: '主页上已有的视频评论多少条，在「编辑要求」里改'}),
            h('small', {text: blReplyText(b), title: '回复别人评论的设置，在「编辑要求」里改'}),
            b.enabled ? null : h('small', {text: '已暂停，不看主页，也不写稿、不发评论'})))),
          h('td', {}, pc ? h('span', {class: 'clip', text: blName(pc)}) : h('span', {class: 'muted', text: '电脑已移除'})),
          h('td', {}, h('label', {class: 'switch'}, sw, h('i', {'aria-hidden': 'true'}), h('span', {class: 'sr', text: '自动发送'}))),
          h('td', {}, h('label', {class: 'switch'}, skip, h('i', {'aria-hidden': 'true'}), h('span', {class: 'sr', text: '跳过已评论'}))),
          h('td', {}, b.last_scan_at ? h('span', {class: 'num', text: ago(b.last_scan_at, now)}) : h('span', {class: 'muted', text: '还没看过'}),
            b.last_error ? h('small', {class: 'bl-err', text: b.last_error}) : null),
          h('td', {class: 'num', text: String(b.waiting)}),
          h('td', {class: 'r'}, h('div', {class: 'bl-acts bl-inline'},
            withFk(btn('编辑要求', {kind: 'ghost sm', icon: 'edit', aria: '编辑要求：' + nick, onclick: e => this.editBlogger(b, e.currentTarget)}), fk + 'edit'),
            withFk(btn(b.enabled ? '暂停' : '恢复', {kind: 'ghost sm', icon: b.enabled ? 'pause' : 'playo', aria: (b.enabled ? '暂停：' : '恢复：') + nick, onclick: e => this.setEnabled(b, e.currentTarget)}), fk + 'on'),
            withFk(btn('删除', {kind: 'ghost sm', cls: 'btn--quiet-danger', icon: 'trash', aria: '删除：' + nick, onclick: e => this.removeBlogger(b, e.currentTarget)}), fk + 'del')), menu));
      });
      const table = h('table', {class: 'tbl bl-tbl'}, h('caption', {class: 'sr', text: '博主列表，共 ' + bs.length + ' 个'}),
        h('thead', {}, h('tr', {}, ['博主', this.pf === 'wechat' ? '评论用的电脑' : '评论用的账号', '自动发送', '跳过已评论', '上次查看', '未发出', '操作'].map((t, i) => h('th', {scope: 'col', class: i === 6 ? 'r' : null, text: t})))),
        h('tbody', {}, rows));
      fill(this.blEl, h('div', {class: 'tbl-wrap'}, table), this.pf !== 'wechat' ? null : h('p', {class: 'bl-hint bl-foot', text: '「自动发送」打开后，AI 写好的评论不用你确认，到时间就会发出。「跳过已评论」打开后，按微信去重：电脑上现在登录的这个微信评论过的视频不再评论（换了电脑、删了博主再加回来也认得出），换一个微信就照常评论；换了微信想把前一个微信评论过的视频再评一遍，删掉博主再加回来。关着就从第一个视频开始照常评论。顶部的「我确认后发」只管你自己视频号的评论回复。'}));
    });
  },

  popMenu(anchor, label, entries) { return VIEWS.accounts.popMenu.call({pageEl: this.root}, anchor, label, entries); },

  async setSend(id, sw) {
    const want = sw.checked;
    sw.disabled = true;
    try { await api('PATCH', '/bloggers/' + id, {auto_send: want}); } catch (e) {
      toast(e.message, 'err');
      if (sw.isConnected) { sw.checked = !want; sw.disabled = false; }
      return;
    }
    toast(want ? '以后这个博主的评论会自动发出' : '以后这个博主的评论要你确认才发');
    await this.loadOverview();
  },

  async setSkip(id, sw) {
    const want = sw.checked;
    sw.disabled = true;
    let res;
    try { res = await api('PATCH', '/bloggers/' + id, {skip_commented: want}); } catch (e) {
      toast(e.message, 'err');
      if (sw.isConnected) { sw.checked = !want; sw.disabled = false; }
      return;
    }
    const n = (res && res.skipped) || 0;
    toast(!want ? '以后这个博主的视频照常评论，已经跳过的不会补发'
      : n ? '跳过了 ' + n + ' 条这个微信已经评论过的视频，以后评论过的也不再评论' : '以后这个微信评论过的视频不再评论');
    await this.loadOverview();
  },

  async setEnabled(b, button) {
    const nick = blNick(b);
    await busy(button, async () => {
      await api('PATCH', '/bloggers/' + b.id, {enabled: !b.enabled});
      toast(b.enabled ? '已暂停「' + nick + '」' : '已恢复「' + nick + '」');
      await this.loadOverview();
    });
  },

  async removeBlogger(b, button) {
    const nick = blNick(b);
    if (!(await confirmBox('删除博主「' + nick + '」？', '还没发出的评论会一起删掉；已经发出的和发送失败的记录会留着。删除后不能恢复。', '删除博主', true))) return;
    await busy(button && button.isConnected ? button : null, async () => {
      await api('DELETE', '/bloggers/' + b.id);
      toast('已删除「' + nick + '」');
      await this.loadAll();
    });
    if (!this.blEl.contains(document.activeElement)) { const first = this.blEl.querySelector('button, input'); if (first) first.focus({preventScroll: true}); }   // 只还焦点，不滚动页面（同 core.js keepFocus）
  },

  editBlogger(b, button) {
    const nick = blNick(b);
    const text = h('textarea', {class: 'textarea', id: 'bl-ins', maxlength: '300', rows: '4', 'aria-describedby': 'bl-ins-h'});
    text.value = b.instruction || '';
    const pcs = this.data.helpers.filter(x => x.status === 'active' && x.owner_id === b.owner_id && blPfOf(x.kind) === (b.platform || 'wechat'));
    // 博主原来的电脑被移除了：只剩一台也要能换过去（没有已配对的电脑就不显示）
    const pick = pcs.length && (pcs.length > 1 || !pcs.some(x => x.id === b.helper_id)) ? h('select', {class: 'select', id: 'bl-ins-pc'}, pcs.map(x => h('option', {value: String(x.id), text: blName(x), selected: x.id === b.helper_id}))) : null;
    const form = h('div', {class: 'stack bl-form'},
      h('div', {class: 'field'}, h('label', {for: text.id, text: '评论要求'}), text,
        h('span', {class: 'hint', id: 'bl-ins-h', text: '告诉 AI 给这个博主评论时要注意什么，比如语气、不要提什么。最多 300 个字，留空就用默认写法。'})),
      pick ? h('div', {class: 'field'}, h('label', {for: pick.id, text: (b.platform || 'wechat') === 'wechat' ? '评论用的电脑' : '评论用的账号'}), pick) : null);
    const bk = this.backlogField(form, b.backlog);
    form.append(bk.node);
    const rf = this.replyFields(form, b);
    form.append(rf.node);
    const save = btn('保存', {kind: 'primary', onclick: e => busy(e.currentTarget, async () => {
      const body = {instruction: text.value.trim()};
      if (pick && Number(pick.value) !== b.helper_id) body.helper_id = Number(pick.value);
      const backlog = bk.read();
      if (backlog === null) return;
      if (backlog !== b.backlog) body.backlog = backlog;                       // 改了才送：后端会重新从主页补读旧视频
      const reply = rf.read();
      if (reply === null) return;
      Object.assign(body, reply);                                              // 四个回复设置也是改了才送
      let r;
      try { r = await api('PATCH', '/bloggers/' + b.id, body); } catch (err) {
        formError(form, err.message, /要求/.test(err.message) ? text : /已有的视频/.test(err.message) ? bk.input : rf.focusFor(err.message));
        return;
      }
      closeModal();
      toast(r && r.rewritten > 0 ? '「' + nick + '」已保存，' + r.rewritten + ' 条还没发出的评论改成回复重写' : '「' + nick + '」已保存');
      await this.loadOverview();
    })});
    modal({title: '「' + nick + '」的设置', icon: 'edit', returnTo: button, body: form, actions: [btn('取消', {onclick: () => closeModal()}), save]});
  },

  /** 「主页上已有的视频」：评论最近 N 条（1–500）或全部。添加博主、编辑要求两个弹窗共用。
   *  read() 返回条数（全部是 -1），填得不对就在表单上说明并返回 null。 */
  backlogField(form, value) {
    const all = value === BL_BACKLOG.all;
    const radio = (v, label, checked) => h('label', {class: 'opt-pill'}, h('input', {type: 'radio', name: 'bl-backlog', value: v, checked}), h('span', {text: label}));
    const input = h('input', {class: 'input num', type: 'number', inputmode: 'numeric', id: 'bl-backlog-n', min: '1', max: String(BL_BACKLOG.max),
      value: String(all || !value ? BL_BACKLOG.def : value), disabled: all, 'aria-label': '评论最近几条已有的视频'});
    const node = h('fieldset', {class: 'field bl-set', 'aria-describedby': 'bl-backlog-h'}, h('legend', {class: 'lbl', text: '主页上已有的视频'}),
      h('div', {class: 'opt-pills'}, radio('recent', '评论最近', !all), h('span', {class: 'unit bl-unit'}, input, h('span', {text: '条'})), radio('all', '全部', all)),
      h('span', {class: 'hint', id: 'bl-backlog-h', text: '添加之后新发的视频都会评论。旧视频越多，读视频和写评论排队越久，每天还受「每天最多」上限限制。'}));
    const pickAll = () => node.querySelector('input[name="bl-backlog"]:checked').value === 'all';
    node.addEventListener('change', () => { input.disabled = pickAll(); });
    const read = () => {
      if (pickAll()) return BL_BACKLOG.all;
      const n = Number(input.value);
      if (input.value.trim() === '' || !Number.isInteger(n) || n < 1 || n > BL_BACKLOG.max) {
        formError(form, '「主页上已有的视频」要填 1 到 ' + BL_BACKLOG.max + ' 条，或者选「全部」', input);
        return null;
      }
      return n;
    };
    return {node, input, read};
  },

  /** 「编辑要求」里的六个设置：回复比例、门槛、人数、间隔，再加看主页间隔和新视频跟进时长。read() 返回改过的项（没改就是 {}），
   *  填得不对就在表单上说明并返回 null；focusFor(报错) 按后端报错里「」里的字段名找回输入框。 */
  replyFields(form, b) {
    const FIELDS = [
      ['reply_share', '回复别人评论的比例', '%', '其余发一级评论；100% 就是只回复，不发一级评论', 0, 100, '「回复别人评论的比例」要填 0 到 100 的整数'],
      ['reply_threshold', '评论超过几条才按比例回复', '条', '其余发一级评论；填 0 就是所有视频；比例 100% 时不看这一项', 0, null, '「评论超过几条」要填 0 或更大的整数'],
      ['reply_people', '每个视频回复几个人', '人', '每条回给不同的人，人不够就有几个回几个', 1, null, '「每个视频回复几个人」至少填 1'],
      ['reply_gap_minutes', '同一个视频两条回复至少隔', '分钟', '填 0 就只按这台电脑平常的发送间隔', 0, null, '「同一个视频两条回复的间隔」要填 0 或更大的整数'],
      ['scan_minutes', '看主页间隔', '分钟', '最短 15 分钟；越短越容易被微信限制。每台电脑每天最多看 200 次主页', 15, 1440, '「看主页间隔」要填 15 到 1440 的整数'],
      ['follow_hours', '新视频跟进时长', '小时', '视频发布后这么久内，评论多了就回去补回复；填 0 不跟进；只在回复比例 100% 时有效', 0, 72, '「新视频跟进时长」要填 0 到 72 的整数']];
    // 看主页间隔没单独设过（null）时显示平台的值；没改就不发送，博主继续跟着平台走
    const inputs = {}, cur = key => Number.isInteger(b[key]) ? b[key] : key === 'scan_minutes' ? (Number.isInteger(b.scan_minutes_default) ? b.scan_minutes_default : 15) : BL_REPLY_DEF[key];
    const node = h('div', {class: 'bl-fields'}, FIELDS.map(([key, label, unit, hint, min, max]) => {
      const input = h('input', {class: 'input num', id: 'bl-rp-' + key, type: 'number', inputmode: 'numeric', min: String(min), max: max === null ? null : String(max),
        value: String(cur(key)), 'aria-describedby': 'bl-rp-' + key + '-h'});
      inputs[key] = input;
      return h('div', {class: 'field'}, h('label', {for: input.id, text: label}), h('span', {class: 'unit'}, input, h('span', {text: unit})),
        h('span', {class: 'hint', id: input.id + '-h', text: hint}));
    }));
    const read = () => {
      const out = {};
      for (const [key, , , , min, max, bad] of FIELDS) {
        const n = Number(inputs[key].value);
        if (inputs[key].value.trim() === '' || !Number.isInteger(n) || n < min || (max !== null && n > max)) { formError(form, bad, inputs[key]); return null; }
        if (n !== cur(key)) out[key] = n;
      }
      return out;
    };
    const focusFor = msg => { const f = FIELDS.find(x => msg.includes(x[6].slice(0, x[6].indexOf('」') + 1))); return f ? inputs[f[0]] : null; };
    return {node, read, focusFor};
  },

  // ---- 添加博主：先在电脑微信里打开主页，再让小助手读出当前打开的那个 ----
  addBlogger(button) {
    const live = this.data ? this.data.helpers.filter(x => x.status === 'active' && x.kind === 'wechat_pc') : [];
    if (!live.length) { toast('先添加电脑并配对完成', 'info'); return; }
    let closed = false, timer = null, picked = null, token = 0;       // token：每次查找一个号，换电脑后旧的查找回来也不再画
    const pc = h('select', {class: 'select', id: 'bl-add-pc-sel'}, live.map(x => h('option', {value: String(x.id), text: blName(x) + (x.online ? '' : '（离线）')})));
    const result = h('div', {class: 'bl-found', role: 'status'});
    const form = h('div', {class: 'stack bl-form'},
      h('div', {class: 'callout callout--amber'}, icon('bell'), h('div', {}, h('b', {text: '先在电脑微信里打开博主的主页'}),
        h('p', {text: '在视频号里点进博主的头像，停在博主主页上，再回到这里点「添加当前打开的博主」。'}))),
      live.length > 1 ? h('div', {class: 'field'}, h('label', {for: pc.id, text: '用哪台电脑'}), pc) : null);
    const bk = this.backlogField(form, BL_BACKLOG.def);               // 放在找到的博主下面、「添加所选博主」上面
    const confirm = btn('添加所选博主', {kind: 'primary', icon: 'check', disabled: true, onclick: e => busy(e.currentTarget, async () => {
      const backlog = bk.read();
      if (backlog === null) return;
      try { await api('POST', '/bloggers', {helper_id: Number(pc.value), finder_username: picked.username, nickname: picked.nickname, backlog}); } catch (err) {
        formError(form, err.message, /已有的视频/.test(err.message) ? bk.input : null);
        return;
      }
      closeModal();
      toast('已添加「' + (picked.nickname || picked.username) + '」。AI 写好的评论会先放进「待确认」，你批准后才发；想自动发，可在列表里打开「自动发送」');
      await this.loadOverview();
    })});
    const say = node => result.replaceChildren(node);
    let find = null;
    const stop = () => { clearTimeout(timer); timer = null; find.disabled = false; find.classList.remove('is-busy'); };
    find = btn('添加当前打开的博主', {kind: 'tint', icon: 'search', onclick: async () => {
      const mine = ++token;
      formError(form, '');
      picked = null;
      confirm.disabled = true;
      find.disabled = true;
      find.classList.add('is-busy');
      say(h('p', {class: 'bl-hint', text: '正在让电脑上的小助手读取当前打开的博主…'}));
      let started;
      try { started = await api('POST', '/bloggers/search', {helper_id: Number(pc.value), query: ''}); } catch (err) {
        if (mine !== token) return;
        stop(); say(''); if (!closed) formError(form, err.message); return;
      }
      if (mine !== token) return;
      const until = Date.now() + 5 * 60 * 1000;
      const poll = async () => {
        if (closed || mine !== token) return;
        let s;
        try { s = await api('GET', '/bloggers/search/' + encodeURIComponent(started.search_id)); } catch (err) { if (mine !== token) return; stop(); say(''); if (!closed) formError(form, err.message); return; }
        if (closed || mine !== token) return;
        if (s.state === 'waiting') {
          if (Date.now() > until) { stop(); say(h('p', {class: 'bl-hint', text: '等了 5 分钟小助手也没回应。确认它开着、电脑微信里博主主页还开着，再试一次。'})); return; }
          timer = setTimeout(poll, 1500);
          return;
        }
        stop();
        if (s.state === 'error') { say(''); formError(form, s.error || '小助手没读到博主，请确认博主主页开着再试一次'); return; }
        if (s.state !== 'done') { say(h('p', {class: 'bl-hint', text: '这次查找已经过期了，请再点一次。'})); return; }
        if (!s.accounts.length) { say(h('p', {class: 'bl-hint', text: '没找到博主。请确认电脑微信停在博主的主页上，再点一次。'})); return; }
        const group = h('div', {class: 'bl-pick', role: 'radiogroup', 'aria-label': '找到的博主'}, s.accounts.map((a, i) => {
          const r = h('input', {type: 'radio', name: 'bl-found', value: String(i), checked: s.accounts.length === 1, onchange: () => { picked = a; confirm.disabled = false; }});
          return h('label', {class: 'bl-pick-i'}, r, h('span', {}, h('b', {text: a.nickname || a.username}), h('small', {class: 'num', text: a.username})));
        }));
        say(h('div', {}, h('p', {class: 'bl-hint', text: s.accounts.length === 1 ? '找到了这位博主，确认后添加：' : '找到了这几位，选一位：'}), group));
        result.scrollIntoView({block: 'nearest'});
        if (s.accounts.length === 1) { picked = s.accounts[0]; confirm.disabled = false; confirm.focus(); } else group.querySelector('input').focus();
      };
      poll();
    }});
    pc.addEventListener('change', () => {          // 换了电脑：旧电脑读到的博主不能绑到新电脑上
      token++;
      clearTimeout(timer);
      picked = null;
      confirm.disabled = true;
      stop();
      formError(form, '');
      say(h('p', {class: 'bl-hint', text: '换了电脑，请在那台电脑的微信里打开博主主页，再点「添加当前打开的博主」。'}));
    });
    find.setAttribute('data-focus', '');            // 打开时焦点在「添加当前打开的博主」，不落进下面的条数框
    form.append(h('div', {}, find), result, bk.node);
    modal({title: '添加博主', icon: 'users', tone: 'violet', returnTo: button, body: form, onClose: () => { closed = true; clearTimeout(timer); },
      actions: [btn('取消', {onclick: () => closeModal()}), confirm]});
  },

  // ---- 抖音：添加服务器执行者（选一个已登录的抖音号）、添加抖音博主（填主页网址） ----
  async addDouyinHelper(button) {
    let accounts;
    try { accounts = (await api('GET', '/accounts')).items.map(x => x.account).filter(a => a && a.platform === 'douyin' && a.status !== 'unbound'); } catch (err) { toast(err.message, 'error'); return; }
    const taken = new Set((this.data ? this.data.helpers : []).filter(x => x.kind === 'server_douyin').map(x => x.account_id));
    const free = accounts.filter(a => !taken.has(a.id));
    if (!free.length) { toast(accounts.length ? '你的抖音号都已经添加过了' : '先在「账号」里扫码登录一个抖音号', 'info'); return; }
    const sel = h('select', {class: 'select', id: 'bl-dyh-sel'}, free.map(a => h('option', {value: String(a.id), text: a.nickname || a.uid})));
    const form = h('div', {class: 'stack bl-form'},
      h('div', {class: 'callout callout--amber'}, icon('bell'), h('div', {}, h('b', {text: '先知道三件事'}),
        h('p', {text: '抖音社区自律公约不允许未经允许用自动化手段发评论，号可能被扣分、限流、封号；这个号回复自己作品评论的功能也会受影响。默认每天最多 10 条、每小时 3 条、两条隔 5–15 分钟。'}))),
      h('div', {class: 'field'}, h('label', {for: sel.id, text: '用哪个抖音号'}), sel));
    const go = btn('添加', {kind: 'primary', icon: 'check', onclick: e => busy(e.currentTarget, async () => {
      try { await api('POST', '/helpers/server', {account_id: Number(sel.value)}); } catch (err) { formError(form, err.message); return; }
      closeModal();
      toast('已添加。再点「添加抖音博主」，并在这台执行者上打开「自动评论」');
      await this.loadOverview();
    })});
    modal({title: '添加抖音号', icon: 'bot', returnTo: button, body: form, actions: [btn('取消', {onclick: () => closeModal()}), go]});
  },

  addDouyinBlogger(button) {
    const servers = this.data ? this.data.helpers.filter(x => x.status === 'active' && x.kind === 'server_douyin') : [];
    if (!servers.length) { toast('先点「添加抖音号」', 'info'); return; }
    const pc = h('select', {class: 'select', id: 'bl-dyb-sel'}, servers.map(x => h('option', {value: String(x.id), text: blName(x)})));
    const url = h('input', {class: 'input', id: 'bl-dyb-url', maxlength: '500', autocomplete: 'off', placeholder: 'https://www.douyin.com/user/…'});
    const form = h('div', {class: 'stack bl-form'},
      servers.length > 1 ? h('div', {class: 'field'}, h('label', {for: pc.id, text: '用哪个抖音号'}), pc) : null,
      h('div', {class: 'field'}, h('label', {for: url.id, text: '博主主页网址'}), url,
        h('span', {class: 'hint', text: '在抖音网页版打开博主的主页，把地址栏里的网址复制过来。'})));
    const bk = this.backlogField(form, BL_BACKLOG.def);
    const go = btn('添加博主', {kind: 'primary', icon: 'check', onclick: e => busy(e.currentTarget, async () => {
      const backlog = bk.read();
      if (backlog === null) return;
      try { await api('POST', '/bloggers', {helper_id: Number(pc.value), platform: 'douyin', url: url.value.trim(), backlog}); } catch (err) {
        formError(form, err.message, /已有的视频/.test(err.message) ? bk.input : url);
        return;
      }
      closeModal();
      toast('已添加。AI 写好的评论会先放进「待确认」，你批准后才发');
      await this.loadOverview();
    })});
    url.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); go.click(); } });
    form.append(bk.node);
    url.setAttribute('data-focus', '');
    modal({title: '添加抖音博主', icon: 'users', tone: 'violet', returnTo: button, body: form, actions: [btn('取消', {onclick: () => closeModal()}), go]});
  },

  // ---- B站：添加服务器执行者（选一个已登录的 B站号）、添加 B站博主（填空间网址） ----
  async addBilibiliHelper(button) {
    let accounts;
    try { accounts = (await api('GET', '/accounts')).items.map(x => x.account).filter(a => a && a.platform === 'bilibili' && a.status !== 'unbound'); } catch (err) { toast(err.message, 'error'); return; }
    const taken = new Set((this.data ? this.data.helpers : []).filter(x => x.kind === 'server_bilibili').map(x => x.account_id));
    const free = accounts.filter(a => !taken.has(a.id));
    if (!free.length) { toast(accounts.length ? '你的 B站号都已经添加过了' : '先在「账号」里扫码登录一个 B站号', 'info'); return; }
    const sel = h('select', {class: 'select', id: 'bl-bih-sel'}, free.map(a => h('option', {value: String(a.id), text: a.nickname || a.uid || ('B站号 ' + a.id)})));
    const form = h('div', {class: 'stack bl-form'},
      h('div', {class: 'callout callout--amber'}, icon('bell'), h('div', {}, h('b', {text: '先知道三件事'}),
        h('p', {text: 'B站对自动回复管得严，同样的话反复发会被禁止评论，号可能被限制。自动评论默认关着，第一次发评论请你在场看着。默认每天最多 10 条、每小时 3 条、两条隔 5–15 分钟。'}))),
      h('div', {class: 'field'}, h('label', {for: sel.id, text: '用哪个 B站号'}), sel));
    const go = btn('添加', {kind: 'primary', icon: 'check', onclick: e => busy(e.currentTarget, async () => {
      try { await api('POST', '/helpers/server', {account_id: Number(sel.value), kind: 'server_bilibili'}); } catch (err) { formError(form, err.message); return; }
      closeModal();
      toast('已添加。再点「添加 B站博主」，并在这台执行者上打开「自动评论」');
      await this.loadOverview();
    })});
    modal({title: '添加 B站执行者', icon: 'bot', returnTo: button, body: form, actions: [btn('取消', {onclick: () => closeModal()}), go]});
  },

  addBilibiliBlogger(button) {
    const servers = this.data ? this.data.helpers.filter(x => x.status === 'active' && x.kind === 'server_bilibili') : [];
    if (!servers.length) { toast('先点「添加 B站执行者」', 'info'); return; }
    const pc = h('select', {class: 'select', id: 'bl-bib-sel'}, servers.map(x => h('option', {value: String(x.id), text: blName(x)})));
    const url = h('input', {class: 'input', id: 'bl-bib-url', maxlength: '500', autocomplete: 'off', placeholder: 'https://space.bilibili.com/数字'});
    const form = h('div', {class: 'stack bl-form'},
      servers.length > 1 ? h('div', {class: 'field'}, h('label', {for: pc.id, text: '用哪个 B站号'}), pc) : null,
      h('div', {class: 'field'}, h('label', {for: url.id, text: 'B站博主空间网址'}), url,
        h('span', {class: 'hint', text: '在 B站打开博主的空间页，把地址栏里的网址复制过来，形如 https://space.bilibili.com/数字。'})));
    const bk = this.backlogField(form, BL_BACKLOG.def);
    const go = btn('添加博主', {kind: 'primary', icon: 'check', onclick: e => busy(e.currentTarget, async () => {
      const backlog = bk.read();
      if (backlog === null) return;
      try { await api('POST', '/bloggers', {helper_id: Number(pc.value), platform: 'bilibili', url: url.value.trim(), backlog}); } catch (err) {
        formError(form, err.message, /已有的视频/.test(err.message) ? bk.input : url);
        return;
      }
      closeModal();
      toast('已添加。AI 写好的评论会先放进「待确认」，你批准后才发');
      await this.loadOverview();
    })});
    url.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); go.click(); } });
    form.append(bk.node);
    url.setAttribute('data-focus', '');
    modal({title: '添加 B站博主', icon: 'users', tone: 'violet', returnTo: button, body: form, actions: [btn('取消', {onclick: () => closeModal()}), go]});
  },

  // ----的服务器代发平台（BL_SERVER_PF：小红书、小黑盒）：添加执行者、添加博主。文字照快手 ----
  async addServerHelper(pf, button) {
    const c = BL_SERVER_PF[pf], kind = 'server_' + pf;
    let accounts;
    try { accounts = (await api('GET', '/accounts')).items.map(x => x.account).filter(a => a && a.platform === pf && a.status !== 'unbound'); } catch (err) { toast(err.message, 'error'); return; }
    const taken = new Set((this.data ? this.data.helpers : []).filter(x => x.kind === kind).map(x => x.account_id));
    const free = accounts.filter(a => !taken.has(a.id));
    if (!free.length) { toast(accounts.length ? '你的' + c.acct + '都已经添加过了' : '先在「账号」里扫码登录一个' + c.acct, 'info'); return; }
    const sel = h('select', {class: 'select', id: 'bl-' + pf + 'h-sel'}, free.map(a => h('option', {value: String(a.id), text: a.nickname || a.uid || (c.acct + ' ' + a.id)})));
    const form = h('div', {class: 'stack bl-form'},
      h('div', {class: 'callout callout--amber'}, icon('bell'), h('div', {}, h('b', {text: '先知道三件事'}),
        h('p', {text: c.warn + (c.sends ? '你批准的评论会按限额自动发出。' : '发送功能还在核对：现在只会看主页、读热评、写好评论，批准了也不会发出，第一条真发要你在场时再打开。') + '默认每天最多 10 条、每小时 3 条、两条隔 5–15 分钟。'}))),
      h('div', {class: 'field'}, h('label', {for: sel.id, text: '用哪个' + c.acct}), sel));
    const go = btn('添加', {kind: 'primary', icon: 'check', onclick: e => busy(e.currentTarget, async () => {
      try { await api('POST', '/helpers/server', {account_id: Number(sel.value), kind}); } catch (err) { formError(form, err.message); return; }
      closeModal();
      toast('已添加。再点「添加' + c.name + '博主」，并在这台执行者上打开「自动评论」');
      await this.loadOverview();
    })});
    modal({title: '添加' + c.name + '执行者', icon: 'bot', returnTo: button, body: form, actions: [btn('取消', {onclick: () => closeModal()}), go]});
  },

  addServerBlogger(pf, button) {
    const c = BL_SERVER_PF[pf];
    const servers = this.data ? this.data.helpers.filter(x => x.status === 'active' && x.kind === 'server_' + pf) : [];
    if (!servers.length) { toast('先点「添加' + c.name + '执行者」', 'info'); return; }
    const pc = h('select', {class: 'select', id: 'bl-' + pf + 'b-sel'}, servers.map(x => h('option', {value: String(x.id), text: blName(x)})));
    const url = h('input', {class: 'input', id: 'bl-' + pf + 'b-url', maxlength: '500', autocomplete: 'off', placeholder: c.placeholder});
    const form = h('div', {class: 'stack bl-form'},
      servers.length > 1 ? h('div', {class: 'field'}, h('label', {for: pc.id, text: '用哪个' + c.acct}), pc) : null,
      h('div', {class: 'field'}, h('label', {for: url.id, text: c.name + '博主主页网址'}), url,
        h('span', {class: 'hint', text: '在' + c.site + '打开博主的主页，把地址栏里的网址复制过来，形如 ' + c.example + '。分享短链请先在浏览器里打开再复制。'})));
    const bk = this.backlogField(form, BL_BACKLOG.def);
    const go = btn('添加博主', {kind: 'primary', icon: 'check', onclick: e => busy(e.currentTarget, async () => {
      const backlog = bk.read();
      if (backlog === null) return;
      try { await api('POST', '/bloggers', {helper_id: Number(pc.value), platform: pf, url: url.value.trim(), backlog}); } catch (err) {
        formError(form, err.message, /已有的视频/.test(err.message) ? bk.input : url);
        return;
      }
      closeModal();
      toast(c.sends ? '已添加。AI 写好的评论会先放进「待确认」，你批准的才会按限额发出'
        : '已添加。AI 写好的评论会先放进「待确认」；' + c.name + '的发送功能还在核对，核对完成前批准的评论不会发出');
      await this.loadOverview();
    })});
    url.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); go.click(); } });
    form.append(bk.node);
    url.setAttribute('data-focus', '');
    modal({title: '添加' + c.name + '博主', icon: 'users', tone: 'violet', returnTo: button, body: form, actions: [btn('取消', {onclick: () => closeModal()}), go]});
  },

  // ---- 快手：添加服务器执行者（选一个已登录的快手号）、添加快手博主（填主页网址） ----
  async addKuaishouHelper(button) {
    let accounts;
    try { accounts = (await api('GET', '/accounts')).items.map(x => x.account).filter(a => a && a.platform === 'kuaishou' && a.status !== 'unbound'); } catch (err) { toast(err.message, 'error'); return; }
    const taken = new Set((this.data ? this.data.helpers : []).filter(x => x.kind === 'server_kuaishou').map(x => x.account_id));
    const free = accounts.filter(a => !taken.has(a.id));
    if (!free.length) { toast(accounts.length ? '你的快手号都已经添加过了' : '先在「账号」里扫码登录一个快手号', 'info'); return; }
    const sel = h('select', {class: 'select', id: 'bl-ksh-sel'}, free.map(a => h('option', {value: String(a.id), text: a.nickname || a.uid || ('快手号 ' + a.id)})));
    const form = h('div', {class: 'stack bl-form'},
      h('div', {class: 'callout callout--amber'}, icon('bell'), h('div', {}, h('b', {text: '先知道三件事'}),
        h('p', {text: '快手对重复、引流的评论管得严，号可能被限制评论。你批准的评论会按限额自动发出。默认每天最多 10 条、每小时 3 条、两条隔 5–15 分钟。'}))),
      h('div', {class: 'field'}, h('label', {for: sel.id, text: '用哪个快手号'}), sel));
    const go = btn('添加', {kind: 'primary', icon: 'check', onclick: e => busy(e.currentTarget, async () => {
      try { await api('POST', '/helpers/server', {account_id: Number(sel.value), kind: 'server_kuaishou'}); } catch (err) { formError(form, err.message); return; }
      closeModal();
      toast('已添加。再点「添加快手博主」，并在这台执行者上打开「自动评论」');
      await this.loadOverview();
    })});
    modal({title: '添加快手执行者', icon: 'bot', returnTo: button, body: form, actions: [btn('取消', {onclick: () => closeModal()}), go]});
  },

  addKuaishouBlogger(button) {
    const servers = this.data ? this.data.helpers.filter(x => x.status === 'active' && x.kind === 'server_kuaishou') : [];
    if (!servers.length) { toast('先点「添加快手执行者」', 'info'); return; }
    const pc = h('select', {class: 'select', id: 'bl-ksb-sel'}, servers.map(x => h('option', {value: String(x.id), text: blName(x)})));
    const url = h('input', {class: 'input', id: 'bl-ksb-url', maxlength: '500', autocomplete: 'off', placeholder: 'https://www.kuaishou.com/profile/3x…'});
    const form = h('div', {class: 'stack bl-form'},
      servers.length > 1 ? h('div', {class: 'field'}, h('label', {for: pc.id, text: '用哪个快手号'}), pc) : null,
      h('div', {class: 'field'}, h('label', {for: url.id, text: '快手博主主页网址'}), url,
        h('span', {class: 'hint', text: '在快手网页版（www.kuaishou.com）打开博主的主页，把地址栏里的网址复制过来，形如 https://www.kuaishou.com/profile/3x…。分享短链请先在浏览器里打开再复制。'})));
    const bk = this.backlogField(form, BL_BACKLOG.def);
    const go = btn('添加博主', {kind: 'primary', icon: 'check', onclick: e => busy(e.currentTarget, async () => {
      const backlog = bk.read();
      if (backlog === null) return;
      try { await api('POST', '/bloggers', {helper_id: Number(pc.value), platform: 'kuaishou', url: url.value.trim(), backlog}); } catch (err) {
        formError(form, err.message, /已有的视频/.test(err.message) ? bk.input : url);
        return;
      }
      closeModal();
      toast('已添加。AI 写好的评论会先放进「待确认」，你批准的才会按限额发出');
      await this.loadOverview();
    })});
    url.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); go.click(); } });
    form.append(bk.node);
    url.setAttribute('data-focus', '');
    modal({title: '添加快手博主', icon: 'users', tone: 'violet', returnTo: button, body: form, actions: [btn('取消', {onclick: () => closeModal()}), go]});
  },

  // ---- 评论队列 ----
  renderTabs() {
    const c = this.data && this.data.counts;                          // 总览还没回来（或刚换平台）：先不显示数字，免得闪一下「0」
    const num = c && {doing: c.pending || 0, todo: (c.drafted || 0) + (c.flagged || 0), queue: (c.approved || 0) + (c.sending || 0),
                      sent: c.sent || 0, failed: c.failed || 0};
    // 每个分页都显示数字，是 0 也显示（使用者 要的）；0 不上色，免得空分页也像要处理
    keepFocus(this.tabsEl, () => this.tabsEl.replaceChildren(...BL_TABS.map(([key, label, , tone]) => {
      const n = num ? num[key] : 0;
      return h('button', {type: 'button', class: 'tab', role: 'tab', 'aria-selected': String(key === this.tab), tabindex: key === this.tab ? null : '-1', dataset: {fk: 'bl-tab-' + key},
        onclick: () => this.setTab(key)}, label, num ? h('b', {class: n ? tone : '', text: n > 999 ? '999+' : n}) : null);
    })));
  },

  /** 队列顶部的进度摘要：各阶段条数由后端照真实流程算好（总览里的 progress），随总览 10 秒刷新一次。 */
  renderProgress() {
    this.progEl.replaceChildren(blProgressLine(this.data.progress, App.now()));
  },

  renderQueue() {
    const rows = this.comments || [];
    this.dirty = false;
    keepFocus(this.qEl, () => {
      if (!rows.length) {
        const doing = blTodoEmpty(this.data && this.data.progress);           // 有处理中的评论时：几条在走、几条停着
        const [ic, title, text] = {
          doing: ['spark', '没有正在处理的视频', '小助手读视频、AI 看视频和写评论的进度会显示在这里。'],
          todo: ['chat', '没有待确认的评论', doing || 'AI 写好、需要你确认的评论会出现在这里，你确认后才会发出。'],
          queue: ['send', '没有排队发送的评论', '确认过的评论会在这里排队，按' + this.pfUnit() + '的限额慢慢发出。'],
          sent: ['send', '还没有发出的评论', '确认过的评论会按' + this.pfUnit() + '的限额慢慢发出，发出后会出现在这里。'],
          failed: ['check', '没有失败的评论', '发送失败、或者发出后没能确认的评论会放在这里。'],
        }[this.tab];
        const go = this.tab === 'todo' && doing ? withFk(btn('查看处理中', {icon: 'spark', onclick: () => {
          this.setTab('doing');
          const tab = this.tabsEl.querySelector('[data-fk="bl-tab-doing"]');                // 按钮随列表一起换掉：焦点交给「处理中」分页
          if (tab) tab.focus();
        }}), 'bl-go-doing') : null;
        this.qEl.replaceChildren(empty(ic, title, text, go));
        return;
      }
      // 立即发送的名次（和后端领取顺序一样），每台电脑已经排了几条：行内说明、徽章、按钮提示都用它
      this.nowRanks = blNowRanks(rows);
      this.nowAhead = new Map();
      for (const c of rows) if (this.nowRanks.has(c.id)) this.nowAhead.set(c.helper_id, (this.nowAhead.get(c.helper_id) || 0) + 1);
      const top = this.tab === 'queue' ? this.queueTop(rows) : this.tab === 'failed' ? this.failedTop(rows) : null;
      this.qEl.replaceChildren(...[top, h('ul', {class: 'bl-q', 'aria-label': BL_TABS.find(t => t[0] === this.tab)[1]}, rows.map(c => this.commentRow(c)))].filter(Boolean));
    });
  },

  /** 「排队发送」顶部：限额说明 +「改限额」+「全部立即发送」。只算还没要求、现在发得了的（和行内按钮一样看 send_hint）；
   *  一条都发不了时按钮禁用，title 写原因（和行内按钮同一写法）。 */
  queueTop(rows) {
    const live = this.pfHelpers().filter(x => x.status === 'active');
    const fresh = rows.filter(c => c.status === 'approved' && !c.send_now_at);
    const can = fresh.filter(c => !c.send_hint), stuck = fresh.length - can.length;
    const why = can.length ? '' : new Set(fresh.map(c => c.send_hint)).size === 1 ? fresh[0].send_hint : '这些评论现在都发不了（原因见各条）';
    const lim = live.length ? withFk(btn('改限额', {kind: 'ghost sm', icon: 'sliders', title: '每天、每小时最多几条，两条隔多久',
      onclick: e => live.length === 1 ? this.editLimits(live[0], e.currentTarget)
        : toast(this.pf === 'wechat' ? '有 ' + live.length + ' 台电脑，限额各管各的：到「我的电脑」里点那台电脑的「限额」'
          : '有 ' + live.length + ' 个账号，限额各管各的：到上面那个账号的卡片里点「限额」', 'info')}), 'bl-q-lim') : null;
    const all = fresh.length ? withFk(btn('全部立即发送', {kind: 'tint sm', icon: 'send', count: can.length || undefined, disabled: !can.length,
      title: why || '不等平时的间隔，一条接一条发出', onclick: e => this.sendNowAll(e.currentTarget, can.map(c => c.id), stuck, blMinGap(can))}), 'bl-now-all') : null;
    return h('div', {class: 'bl-q-top'}, h('p', {class: 'bl-hint bl-q-note', text: blQueueNote(this.pfHelpers(), this.pfUnit())}), lim, all);
  },

  /** 「失败与未确认」顶部：说明 +「全部重发」。不显示条数、不按已加载的行禁用：这一页最多加载 100 条而总数可能更多，
   *  哪些能重发由后端判断（结果未确认、报了风控、读不到视频的老版小助手评论不重发，见 retryAll）。 */
  failedTop(rows) {
    const all = withFk(btn('全部重发', {kind: 'tint sm', icon: 'sync', title: '把失败的评论重新排队，按' + this.pfUnit() + '的限额慢慢发出', onclick: e => this.retryAll(e.currentTarget)}), 'bl-retry-all');
    return h('div', {class: 'bl-q-top'}, h('p', {class: 'bl-hint bl-q-note', text: this.pf === 'wechat'
      ? '结果未确认、报了风控的可能已经发出，要逐条确认后再重发；读不到视频没发出的，换上新版小助手后会自动重新读视频再写。'
      : '结果未确认、报了风控的可能已经发出，要逐条确认后再重发。'}), all);
  },

  commentRow(c) {
    const fk = 'bc' + c.id + '-', gone = c.blogger_nickname === BL_DELETED, now = App.now();
    const edit = c.status === 'drafted' || c.status === 'flagged';
    const stage = c.status === 'pending' ? blStage(c, now) : null;                // 处理中：阶段由后端照真实流程算好
    const urgent = c.status === 'approved' && c.send_now_at > 0;                   // 已要求立即发送
    // 立即发送在这台电脑里排第几（发不了的不排）；还没要求的：这台电脑前面已经排了几条
    const rank = urgent && !c.send_hint ? (this.nowRanks && this.nowRanks.get(c.id)) || 1 : 0;
    const ahead = this.nowAhead ? this.nowAhead.get(c.helper_id) || 0 : 0;
    const nowText = rank ? blNowText(rank, c.helper_busy, c.now_gap) : '';
    // 处理中在等什么；排队发送为什么还没发（立即发送被挡住也是这一句）
    const hint = stage ? c.stage_hint : c.status !== 'approved' ? ''
      : urgent ? (c.send_hint ? '已要求立即发送，但现在发不了：' + c.send_hint : nowText) : c.send_hint;
    let text = null, count = null;
    if (edit) {
      count = h('span', {class: 'cp-count bl-len', id: 'bl-len-' + c.id});
      text = h('textarea', {class: 'textarea bl-edit', rows: '2', maxlength: '400', dataset: {fk: fk + 'text'}, 'aria-label': '评论内容，可以修改：' + c.blogger_nickname, 'aria-describedby': count.id});
      text.value = c.content;
      const max = this.maxLen || 0;
      const updateCount = () => {                                                // 标点、空格不算（规则同后端 comment_chars）
        const n = blChars(text.value.trim());
        count.textContent = max ? n + ' / ' + max + ' 字（标点不算）' : n + ' 字（标点不算）';
        count.classList.toggle('is-over', !!max && n > max);
      };
      updateCount();
      text.addEventListener('input', () => { updateCount(); this.dirty = true; });
    }
    const acts = [];
    if (edit) {
      acts.push(withFk(btn('批准', {kind: 'primary sm', icon: 'check', aria: '批准：' + c.blogger_nickname, onclick: e => this.approve(c, text, e.currentTarget)}), fk + 'ok'),
        withFk(btn('跳过', {kind: 'ghost sm', icon: 'x', aria: '跳过：' + c.blogger_nickname, onclick: e => this.skip(c, e.currentTarget)}), fk + 'skip'));
    } else if (c.status === 'approved') {
      if (!urgent) acts.push(withFk(btn('立即发送', {kind: 'primary sm', icon: 'send', aria: '立即发送：' + c.blogger_nickname, disabled: !!c.send_hint,
        title: c.send_hint || (ahead ? '不等平时的间隔，排在已要求立即发送的 ' + ahead + ' 条后面' + (c.now_gap > 0 ? '，每条至少隔 ' + c.now_gap + ' 秒' : '')
          : '不等平时的间隔，约 ' + BL_NOW_POLL + ' 秒内发出'), onclick: e => this.sendNow(c, e.currentTarget)}), fk + 'now'));
      acts.push(withFk(btn('撤回', {kind: 'ghost sm', icon: 'undo', aria: '撤回：' + c.blogger_nickname, title: '先不发，退回待确认', onclick: e => this.unapprove(c, e.currentTarget)}), fk + 'undo'));
    } else if (c.status === 'failed' && !gone) {
      acts.push(withFk(btn('重发', {kind: 'tint sm', icon: 'sync', aria: '重发：' + c.blogger_nickname, onclick: e => this.retry(c, e.currentTarget)}), fk + 'retry'));
    }
    const when = stage && stage.time ? stage.time : c.status === 'sent' && c.sent_at ? '发出于 ' + fmtTime(c.sent_at, now) : fmtTime(c.created_at, now);
    // 处理中还没写稿：没有评论正文；素材那一行只在素材定了（ready／fallback）时给，免得和阶段说的打架
    const material = stage && c.material_status !== 'ready' && c.material_status !== 'fallback' ? null : this.materialRow(c);
    return h('li', {class: 'bl-c'},
      h('div', {class: 'bl-c-h'},
        h('div', {class: 'bl-c-t'}, h('b', {class: gone ? 'muted' : null, text: c.blogger_nickname}),
          c.description ? h('small', {class: 'clip', title: c.description, text: '视频：' + c.description}) : null),
        h('div', {class: 'bl-c-s'}, stage ? pill(stage.kind, stage.icon, stage.label) : BL_STATUS[c.status] ? pill(...BL_STATUS[c.status]) : statusPill(c.status),
          rank ? pill('wait', 'send', rank > 1 ? '第 ' + rank + ' 条' : '马上发', nowText) : null,
          c.status === 'sent' && c.verified_at ? pill('ok', 'check', '已核对') : null, h('span', {class: 'num bl-hint', text: when}))),
      blReplyLine(c),
      edit ? h('div', {class: 'bl-edit-w'}, text, count) : stage ? null : h('p', {class: 'bl-c-p', text: c.content}),
      hint ? h('p', {class: 'bl-hint', text: hint}) : null,
      material,
      this.summaryBox(c, fk),
      (c.status === 'failed' || c.status === 'flagged') && c.reason ? h('p', {class: 'bl-reason'}, icon('alert'), h('span', {text: c.reason})) : null,
      // 已发出、没核对到：旧评论库里还是旧说法，显示时换成新说法（和后端 UNVERIFIED_REASON 一致）
      c.status === 'sent' && c.reason ? h('p', {class: 'bl-reason bl-reason--soft'}, icon('bell'), h('span', {text: c.reason === BL_UNVERIFIED_OLD ? BL_UNVERIFIED : c.reason})) : null,
      acts.length ? h('div', {class: 'bl-c-acts'}, acts) : null);
  },

  /** 这条评论用了哪些素材（文字规则见 materialLabel）。 */
  materialRow(c) {
    const label = materialLabel(c);
    if (!label) return null;
    return h('p', {class: 'bl-mat bl-hint'}, icon('list'), h('span', {text: '素材：' + label}),
      c.material_status === 'fallback' && c.material_note ? h('span', {class: 'bl-mat-why', text: '说明：' + c.material_note}) : null);
  },

  /** 可展开的「AI 看到的内容」。每 10 秒重画一次队列，所以把展开着的记下来。 */
  summaryBox(c, fk) {
    if (!c.summary) return null;
    this.sumOpen = this.sumOpen || new Set();
    const box = h('details', {class: 'bl-sum', open: this.sumOpen.has(c.id) || null, ontoggle: () => { if (box.open) this.sumOpen.add(c.id); else this.sumOpen.delete(c.id); }},
      withFk(h('summary', {text: 'AI 看到的内容'}), fk + 'sum'), h('p', {class: 'bl-c-p', text: c.summary}));
    return box;
  },

  async afterAction() {
    await this.loadAll();
    if (!this.qEl.contains(document.activeElement)) { const first = this.qEl.querySelector('button, textarea') || this.tabsEl.querySelector('[aria-selected="true"]'); if (first) first.focus({preventScroll: true}); }   // 只还焦点，不滚动页面（同 core.js keepFocus）
  },

  async approve(c, text, button) {
    const body = text.value.trim() !== c.content ? {content: text.value.trim()} : {};
    await busy(button, async () => {
      await api('POST', '/blog-comments/' + c.id + '/approve', body);
      toast('已批准，会按限额排队发出');
      this.dirty = false;
      await this.afterAction();
    });
  },

  async unapprove(c, button) {
    await busy(button, async () => {
      try { await api('POST', '/blog-comments/' + c.id + '/unapprove'); } catch (e) {
        if (e.status === 409) {                                             // 小助手刚领走、或者已经发出：说明原因，刷新列表
          toast(e.message, 'err');
          await this.afterAction();
          return;
        }
        throw e;
      }
      toast('已撤回，退回待确认，可以修改或跳过');
      await this.afterAction();
    });
  },

  /** 立即发送一条：不等平时的间隔和每小时上限；每天上限照旧。提示照刷新后的名次说（第几条、小助手忙不忙）。 */
  async sendNow(c, button) {
    await busy(button, async () => {
      try { await api('POST', '/blog-comments/' + c.id + '/send-now'); } catch (e) {
        if (e.status === 409) {                                             // 小助手刚领走、已经发出、或者被撤回了：说明原因，刷新列表
          toast(e.message, 'err');
          await this.afterAction();
          return;
        }
        throw e;
      }
      await this.afterAction();
      const row = (this.comments || []).find(x => x.id === c.id);
      const k = row && this.nowRanks ? this.nowRanks.get(c.id) : 0;
      toast(k ? '已安排立即发送：' + blNowText(k, row.helper_busy, row.now_gap)
        : row && row.send_hint ? '已安排立即发送，但现在发不了：' + row.send_hint : '已安排立即发送');
    });
  },

  /** 全部立即发送：ids 是现在发得了的那几条（和行内按钮一致）；stuck 条现在发不了，这次不安排。 */
  async sendNowAll(button, ids, stuck, gap) {
    const n = ids.length, skipped = stuck ? '另有 ' + stuck + ' 条现在发不了（原因见各条），这次不安排' : '';
    const whose = App.isAdmin() ? '包括所有成员排队的评论。' : '';
    if (!(await confirmBox('把 ' + n + ' 条排队的评论立即发出？', '会一条接一条发出，' + (gap > 0 ? '每两条之间至少隔 ' + gap + ' 秒，' : '') + '不等平时的间隔和每小时上限；每天上限照旧。小助手领走之前还能「撤回」。'
      + (skipped ? skipped + '。' : '') + whose, '全部立即发送'))) return;
    await busy(button && button.isConnected ? button : null, async () => {
      const r = await api('POST', '/blog-comments/send-now', {ids});
      toast(r.count ? '已安排 ' + r.count + ' 条立即发送，会一条接一条发出' + (skipped ? '；' + skipped : '') : '没有可以立即发送的评论了', r.count ? undefined : 'info');
      await this.afterAction();
    });
  },

  /** 全部重发：先 dry_run 问后端有几条能重发、几条要逐条确认或等新版小助手；确认框在 busy 之外弹。 */
  async retryAll(button) {
    const dry = await busy(button && button.isConnected ? button : null, () => api('POST', '/blog-comments/retry-all', {dry_run: true, platform: this.pf}));
    if (!dry) return;
    const skipped = [dry.unconfirmed ? '另有 ' + dry.unconfirmed + ' 条结果未确认或报了风控，可能已经发出，要逐条确认后重发' : '',
      dry.blind ? '另有 ' + dry.blind + ' 条读不到视频没发出，换上新版小助手后会自动重新读视频再写' : ''].filter(Boolean).join('。');
    if (!dry.count && !dry.rewritten) { toast('没有可以重发的评论：' + (skipped || '现在没有失败的评论'), 'info'); return; }
    const n = dry.count + (dry.rewritten || 0), whose = App.isAdmin() ? '包括所有成员失败的评论。' : '';
    const rw = blRewriteNote(dry.rewritten);
    if (!(await confirmBox('把 ' + n + ' 条失败的评论重新排队？', '会按' + this.pfUnit() + '的限额慢慢发出，不插队。' + (rw ? '其中 ' + rw + '。' : '') + (skipped ? skipped + '。' : '') + whose, '全部重发'))) return;
    await busy(button && button.isConnected ? button : null, async () => {
      const r = await api('POST', '/blog-comments/retry-all', {platform: this.pf});
      const done = blRewriteNote(r.rewritten);
      toast('已把 ' + r.count + ' 条失败的评论重新排队' + (done ? '；另有 ' + done : '') + (skipped ? '；' + skipped : ''));
      await this.afterAction();
    });
  },

  async skip(c, button) {
    if (!(await confirmBox('跳过这条评论？', '跳过后不会发出，也不能恢复。', '跳过', true))) return;
    await busy(button, async () => {
      await api('POST', '/blog-comments/' + c.id + '/skip');
      toast('已跳过');
      this.dirty = false;
      await this.afterAction();
    });
  },

  async retry(c, button) {
    let confirmed = false;
    if (String(c.reason).startsWith(BL_UNCONFIRMED)) {
      if (!(await confirmBox('确认重发？', c.reason + '。微信那边可能已经有这条评论，确认没发出再重发，否则会重复。', '确认没发出，重发', true))) return;
      confirmed = true;
    } else if (String(c.reason).startsWith(BL_RISK)) {
      if (!(await confirmBox('确认重发？', '这条评论报了风控，微信那边可能已经有这条评论，确认没发出再重发，否则会重复。', '确认没发出，重发', true))) return;
      confirmed = true;
    }
    await busy(button, async () => {
      let r;
      try { r = await api('POST', '/blog-comments/' + c.id + '/retry', {confirm: confirmed}); } catch (e) {
        if (!(e.status === 409 && e.data && e.data.needs_confirm)) throw e;
        if (!(await confirmBox('确认重发？', e.message, '确认没发出，重发', true))) return;
        r = await api('POST', '/blog-comments/' + c.id + '/retry', {confirm: true});
      }
      toast(blRetryToast(r));
      await this.afterAction();
    });
  },
};
