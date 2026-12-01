"""「标成已回复」「已在别处回复」页面（views.js）的检查：写死的文案、接口路径、按平台分的确认框。

静态检查之外，有 node 时把 views.js 载进 vm、换上假的 h／btn／api／confirmBox，真的跑 send() 和 statusBlock()。"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
VIEWS = ROOT / "sph_reply" / "webui" / "views.js"
EXTRA_CSS = ROOT / "design" / "ui-extra.css"
APP_CSS = ROOT / "sph_reply" / "webui" / "app.css"
ST_ACT_CSS = ".cp-status .st-act{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-top:8px}"

# 确认框正文（设计 C4、C6，主会话 11-19 决定 6）
APP_LOOK = ("上次发送的结果没有确认，{app}里可能已经有这条回复了。请先到{app} App 里看这条评论下面有没有这条回复："
            "看到了就点「标成已回复」；确定没有发出去再重发。")
SYNC_LOOK = "上次发送的结果没有确认，{app}那边可能已经有这条回复了。建议先点「立即同步核对」；确定没有发出去再重发。"
ELSEWHERE_CHANNELS = "号主已经在{app}里回过这条评论。再发就是这个号在这条评论下的第二条回复。"
ELSEWHERE_RECHECKED = "号主已经在{app}里回过这条评论。点了以后发送前还会再查一次：号主那条还在就不发，删掉了才会发出去。"


def views() -> str:
    return VIEWS.read_text(encoding="utf-8")


def block(text: str, start: str, end: str) -> str:
    i = text.index(start)
    return text[i:text.index(end, i)]


# 载入 views.js 以后换上的假函数（都是 core.js／app.js 里的，views.js 自己没声明）
STUBS = r"""
var calls = {confirm: [], api: [], toast: []};
var answers = [], replies = [];
function h(tag, attrs, ...kids) {
  return {tag, attrs: attrs || {}, kids: kids.flat(Infinity).filter(k => k !== null && k !== undefined && k !== false)};
}
function btn(label, opts) { return {btn: label, opts: opts || {}}; }
function tile(kind, ic, cls) { return {tile: ic, cls}; }
function scanApp(code) { return {channels: '微信', kuaishou: '快手', douyin: '抖音'}[code] || code; }
function cpath(aid, id, tail) { return '/accounts/' + aid + '/comments/' + id + (tail || ''); }
function ckey(d) { return d.account_id + ':' + d.id; }
function needsScan(ac) { return !!ac.account.login_required; }
function acctName(n) { return n || ''; }
function toast(m, kind) { calls.toast.push([m, kind || '']); }
async function busy(button, task) { try { return await task(); } catch (e) { toast(e.message, 'err'); } }
async function confirmBox(title, text, ok, danger) {
  calls.confirm.push({title, text, ok, danger: !!danger});
  return answers.length ? answers.shift() : true;
}
async function api(method, path, body) {
  calls.api.push({method, path, body: body || null});
  const r = replies.shift();
  if (r instanceof Error) throw r;
  return r || {};
}
function conflict(kind) { const e = new Error('要再确认'); e.data = {needs_confirm: true, confirm_kind: kind}; return e; }
function useAcct(platform, extra) {
  App.acct = () => ({account: Object.assign({id: 1, platform, nickname: '号'}, extra || {}), engine: {}, role: 'owner'});
}
function view(d) {
  const v = Object.create(VIEWS.comments);
  v.detail = d; v.textEl = {value: '谢谢', focus() {}}; v.advance = async () => {}; v.select = () => {};
  return v;
}
// 状态块：说明文字下面那一行按钮（.st-act），没有就是 null；顺带数一数没放进按钮行的散按钮
function actRow(b) {
  const inner = b.kids.find(k => k && k.tag === 'div');
  const row = inner.kids.find(k => k && k.tag === 'div' && k.attrs.class === 'st-act');
  return {row: row ? row.kids.map(k => k.btn) : null, loose: inner.kids.filter(k => k && k.btn).length};
}
"""


def run_views(tmp_path: Path, body: str):
    """在 node 里载入 views.js 和上面的假函数，跑 body（async 函数体，return 的值转成 JSON 带回来）。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("没有 node")
    case = tmp_path / "case.js"
    case.write_text(STUBS + "\nthis.done = (async () => {\n" + body + "\n})();\n", encoding="utf-8")
    runner = ("const fs = require('fs'), vm = require('vm');"
              "const box = {console, setTimeout, clearTimeout}; vm.createContext(box);"
              "vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), box);"
              "vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), box);"
              "box.done.then(r => process.stdout.write(JSON.stringify(r)),"
              " e => { console.error(e && e.stack || String(e)); process.exit(1); });")
    r = subprocess.run([node, "-e", runner, str(VIEWS), str(case)], capture_output=True, text=True,
                       encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_views_js_parses():
    node = shutil.which("node")
    if not node:
        pytest.skip("没有 node")
    r = subprocess.run([node, "--check", str(VIEWS)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_mark_sent_button_and_confirm_text():
    text = views()
    for s in ("'/mark-sent'", "btn('标成已回复', {kind: 'sm', icon: 'check'", "'看到了，标成已回复'", "'已标成已回复，不会再发'"):
        assert s in text, s


def test_send_confirm_is_split_by_platform_and_kind():
    text = views()
    for s in ("'确定要再发一次吗？'", "'我确定，再发一次'", "'建议先点「立即同步核对」'",
              "' App 里看这条评论下面有没有这条回复'", "'号主已经回过这条，还要再回一条吗？'", "'还要再回'", "confirm_kind"):
        assert s in text, s
    assert "'建议先点「立即同步」核对'" not in text


def test_replied_elsewhere_and_confirmed_display():
    text = views()
    for s in ("'已忽略：已在别处回复'", "'在平台上确认已回复'", "'确认'", "d.replied_elsewhere", "d.maybe_sent", "d.can_check"):
        assert s in text, s


def test_platform_name_uses_scan_app():
    text = views()
    assert "scanApp(" in text
    for head in ("statusBlock(d, now) {", "async send(button", "async markSent(button"):
        start = text.index(head)
        assert "this.appName(d)" in text[start:start + 2500], head
    start = text.index("appName(d) {")
    assert "scanApp(" in text[start:start + 300]
    assert "'channels'" in text[start:start + 300]


# ---- 整体审查后的修复 ----

def test_replied_elsewhere_confirm_text_is_split_by_platform():
    """主会话决定 6：只有视频号没有发送前复查，正文按 platform === 'channels' 分两段；标题、按钮、danger 不变。"""
    send = block(views(), "async send(button", "async skip(button")
    assert "platform === 'channels'" in send
    assert "只有视频号没有发送前复查" in send
    assert "'号主已经在' + app + '里回过这条评论。再发就是这个号在这条评论下的第二条回复。'" in send
    assert "'号主已经在' + app + '里回过这条评论。点了以后发送前还会再查一次：号主那条还在就不发，删掉了才会发出去。'" in send
    elsewhere = send[send.index("'号主已经回过这条，还要再回一条吗？'"):send.index("'还要再回'")]
    assert "can_check" not in elsewhere


def test_replied_elsewhere_confirm_box_in_node(tmp_path):
    got = run_views(tmp_path, """
      const out = {};
      for (const platform of ['channels', 'kuaishou']) {
        calls.confirm = []; calls.api = []; answers = [false];
        useAcct(platform);
        await view({account_id: 1, id: 'c1', confirm_kind: 'replied_elsewhere', can_check: platform === 'channels'}).send(null);
        out[platform] = {box: calls.confirm, api: calls.api.length};
      }
      return out;""")
    for platform, app, body in (("channels", "微信", ELSEWHERE_CHANNELS), ("kuaishou", "快手", ELSEWHERE_RECHECKED)):
        assert got[platform]["box"] == [{"title": "号主已经回过这条，还要再回一条吗？", "text": body.format(app=app),
                                         "ok": "还要再回", "danger": True}], platform
        assert got[platform]["api"] == 0


def test_maybe_sent_confirm_never_suggests_sync_check():
    """第 10 条：手动忽略但点过发送的行，正文一律是「到 App 里看」那段；结果未确认照旧按 can_check 分。"""
    send = block(views(), "async send(button", "async skip(button")
    assert "d.confirm_kind !== 'maybe_sent' && d.can_check !== false" in send
    assert "'建议先点「立即同步核对」'" in send and "' App 里看这条评论下面有没有这条回复'" in send


def test_resend_confirm_text_by_kind_and_platform_in_node(tmp_path):
    got = run_views(tmp_path, """
      const out = [];
      for (const [platform, kind, canCheck] of [['channels', 'maybe_sent', true], ['kuaishou', 'maybe_sent', false],
                                              ['channels', 'unconfirmed', true], ['kuaishou', 'unconfirmed', false],
                                              ['channels', 'unconfirmed', undefined]]) {
        calls.confirm = []; calls.api = []; answers = [false];
        useAcct(platform);
        await view({account_id: 1, id: 'c1', confirm_kind: kind, can_check: canCheck}).send(null);
        out.push({box: calls.confirm, api: calls.api.length});
      }
      return out;""")
    expect = [APP_LOOK.format(app="微信"), APP_LOOK.format(app="快手"), SYNC_LOOK.format(app="微信"),
              APP_LOOK.format(app="快手"), SYNC_LOOK.format(app="微信")]
    for i, text in enumerate(expect):
        assert got[i]["box"] == [{"title": "确定要再发一次吗？", "text": text, "ok": "我确定，再发一次", "danger": True}], i
        assert got[i]["api"] == 0, i


def test_a_conflict_with_a_new_kind_after_confirming_asks_again_by_the_new_kind():
    """I2：确认过以后后端回 409 说种类变了，按新种类再问；replies_unread 那一支不动。"""
    send = block(views(), "async send(button", "async skip(button")
    assert ("e.data && e.data.needs_confirm && e.data.confirm_kind !== 'replies_unread'"
            " && (!confirmed || e.data.confirm_kind !== d.confirm_kind)") in send
    assert "d.confirm_kind = e.data.confirm_kind || 'unconfirmed'; return this.send(button, false, repliesChecked);" in send
    assert "if (e.data && e.data.confirm_kind === 'replies_unread' && !repliesChecked) {" in send


def test_a_conflict_with_a_new_kind_in_node(tmp_path):
    got = run_views(tmp_path, """
      useAcct('channels');
      const d = {account_id: 1, id: 'c1', nickname: '粉丝', confirm_kind: 'unconfirmed', can_check: true};
      replies = [conflict('replied_elsewhere'), {}];
      await view(d).send(null);
      const first = {box: calls.confirm.map(c => [c.title, c.text]),
                     sent: calls.api.map(a => [a.body.confirm, a.body.confirm_kind]),
                     toast: calls.toast.map(t => t[1] + t[0])};
      // 同一种又回 409（不该发生）：不再问，照常报错，不会一直转圈
      calls.confirm = []; calls.api = []; calls.toast = [];
      replies = [conflict('unconfirmed')];
      await view({account_id: 1, id: 'c2', confirm_kind: 'unconfirmed', can_check: true}).send(null);
      const same = {box: calls.confirm.length, api: calls.api.length, toast: calls.toast};
      // 新种类的确认框点了取消：不再发
      calls.confirm = []; calls.api = []; calls.toast = [];
      replies = [conflict('replied_elsewhere')]; answers = [true, false];
      await view({account_id: 1, id: 'c3', confirm_kind: 'unconfirmed', can_check: true}).send(null);
      const cancelled = {box: calls.confirm.length, api: calls.api.length};
      return {first, same, cancelled};""")
    first = got["first"]
    assert first["box"] == [["确定要再发一次吗？", SYNC_LOOK.format(app="微信")],
                            ["号主已经回过这条，还要再回一条吗？", ELSEWHERE_CHANNELS.format(app="微信")]]
    assert first["sent"] == [[True, "unconfirmed"], [True, "replied_elsewhere"]]
    assert len(first["toast"]) == 1 and first["toast"][0].startswith("已回复 粉丝")
    assert got["same"] == {"box": 1, "api": 1, "toast": [["要再确认", "err"]]}
    assert got["cancelled"] == {"box": 2, "api": 1}


def test_blocked_account_still_offers_mark_sent():
    """I3：登录失效等发不出去时，能标的行照样给「标成已回复」（不碰平台、不用登录）；不加新文案。"""
    status = block(views(), "statusBlock(d, now) {", "autoGrow(el) {")
    assert "d.can_mark_sent ? [rescan, markBtn].filter(Boolean) : rescan" in status


def test_status_block_buttons_sit_in_one_spaced_row():
    """主会话决定 5：状态块的按钮放进 .st-act（按钮间 8px、和说明文字隔 8px），只有一个按钮的也一样。"""
    status = block(views(), "statusBlock(d, now) {", "autoGrow(el) {")
    assert "h('div', {class: 'st-act'}, extra)" in status
    extra = EXTRA_CSS.read_text(encoding="utf-8")
    assert extra.count(ST_ACT_CSS) == 1
    assert extra.index(ST_ACT_CSS) > extra.index(".cp-status .st-ic .ic{")
    assert APP_CSS.read_text(encoding="utf-8").count(ST_ACT_CSS) == 1      # 由 design/build_ui.py 生成


def test_status_block_button_rows_in_node(tmp_path):
    got = run_views(tmp_path, """
      const out = {};
      const run = (name, platform, extra, d) => { useAcct(platform, extra); out[name] = actRow(view(d).statusBlock(d, 0)); };
      const unconfirmed = {account_id: 1, id: 'c1', status: 'failed', reason: '结果未确认：超时', needs_confirm: true,
                           can_mark_sent: true};
      run('lost_can_mark', 'kuaishou', {login_required: true}, Object.assign({}, unconfirmed, {can_check: false}));
      run('lost_plain', 'kuaishou', {login_required: true}, {account_id: 1, id: 'c2', status: 'drafted'});
      run('elsewhere_can_mark', 'kuaishou', {managed_elsewhere: true}, Object.assign({}, unconfirmed, {can_check: false}));
      run('elsewhere_plain', 'kuaishou', {managed_elsewhere: true}, {account_id: 1, id: 'c2', status: 'drafted'});
      run('channels_unconfirmed', 'channels', {}, Object.assign({}, unconfirmed, {can_check: true}));
      run('kuaishou_unconfirmed', 'kuaishou', {}, Object.assign({}, unconfirmed, {can_check: false}));
      run('maybe_sent', 'kuaishou', {}, {account_id: 1, id: 'c3', status: 'skipped', reason: '手动忽略', maybe_sent: true,
                                         can_mark_sent: true});
      run('other_failed', 'channels', {}, {account_id: 1, id: 'c4', status: 'failed', reason: '回复内容是空的'});
      run('drafted', 'channels', {}, {account_id: 1, id: 'c5', status: 'drafted'});
      return out;""")
    assert got == {
        "lost_can_mark": {"row": ["重新扫码", "标成已回复"], "loose": 0},
        "lost_plain": {"row": ["重新扫码"], "loose": 0},
        "elsewhere_can_mark": {"row": ["标成已回复"], "loose": 0},
        "elsewhere_plain": {"row": None, "loose": 0},
        "channels_unconfirmed": {"row": ["立即同步核对", "标成已回复"], "loose": 0},
        "kuaishou_unconfirmed": {"row": ["标成已回复"], "loose": 0},
        "maybe_sent": {"row": ["标成已回复"], "loose": 0},
        "other_failed": {"row": None, "loose": 0},
        "drafted": {"row": None, "loose": 0},
    }
