"""新界面用到的接口：评论去向、粉丝历史、回复来历、按作品筛选、线索跟进、追问已读、批量操作；账号页脚本的静态检查。"""
import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sph_reply import service
from sph_reply.config import load_config
from sph_reply.demo import DemoClient
from sph_reply.engine import Engine
from sph_reply.store import Store
from sph_reply.web import create_app

NOON = int(time.mktime((2026, 11, 11, 12, 0, 0, 0, 0, -1)))
H = {"X-Requested-With": "sph-reply"}


def platform(mode="review", client=None):
    cfg = load_config()
    cfg["reply"].update(mode=mode, delay_minutes=10, fallback_templates=["谢谢"])
    cfg["limits"].update(min_delay_sec=30, max_delay_sec=30)
    cfg["leads"]["intent_keywords"] = ["多少钱"]
    cfg["run"].update(interval_seconds=300, keepalive_seconds=120)
    store = Store()
    engine = Engine(store, cfg, client=client or DemoClient(NOON), completer=None, clock=lambda: NOON,
                    spawn=lambda fn: fn())
    engine.tick()
    return engine, store, TestClient(create_app(engine, allowed_hosts={"testserver"}))


def add(store, cid, nickname="小王", content="拍得不错", status="pending", created_at=NOON, export_id="export_A", **kw):
    store.add(comment_id=cid, export_id=export_id, video_title="t", nickname=nickname, content=content,
              created_at=created_at, status=status, reason="", raw={"commentId": cid}, seen_at=created_at, **kw)


# ---- 总览：评论去向 ----

def test_stats_say_where_the_last_seven_days_of_comments_ended_up():
    store = Store()
    add(store, "a1", status="sent")
    store.set_status("a1", "sent", sent_by="auto", sent_at=NOON)
    add(store, "a2", status="sent")
    store.set_status("a2", "sent", sent_by="manual", sent_at=NOON)
    add(store, "a3", status="flagged")
    add(store, "a4", status="skipped")
    add(store, "a5", status="approved")
    add(store, "a6", status="drafted")
    add(store, "old", status="sent", created_at=NOON - 9 * 86400)
    add(store, "me", status="skipped")
    store.set_status("me", "skipped", reason="自己发的评论")
    assert store.stats(NOON)["outcome"] == {"auto": 1, "manual": 1, "need": 2, "skipped": 1, "waiting": 1, "total": 6}


# ---- 评论详情：粉丝历史与回复来历 ----

def test_comment_detail_carries_the_fans_history():
    engine, store, c = platform()
    add(store, "h1", nickname="小王", content="上次也来过", created_at=NOON - 3 * 86400, status="sent")
    add(store, "h2", nickname="小王", content="再上次", created_at=NOON - 9 * 86400, status="skipped")
    add(store, "other", nickname="别人", content="无关")
    fan = c.get("/api/comments/1001").json()["fan"]
    assert fan["count"] == 3 and fan["replied"] == 1
    assert [r["id"] for r in fan["recent"]] == ["h1", "h2"]         # 不含当前这条，新的在前
    assert fan["recent"][0]["content"] == "上次也来过" and fan["last_at"] == NOON - 3 * 86400


def test_comment_detail_says_how_the_reply_came_about():
    engine, store, c = platform()
    rule = store.rule_add(["多少钱"], ["一百块就能开始"], "exact")
    store.set_status("1003", "drafted", draft="一百块就能开始", ai_draft="一百块就能开始", rule_id=rule)
    via = c.get("/api/comments/1003").json()["via"]
    assert via["rule"] == {"id": rule, "keywords": ["多少钱"], "mode": "exact"}
    via = c.get("/api/comments/1001").json()["via"]
    assert via["rule"] is None and via["ai"] is False               # 没接 AI：来自快捷回复
    store.set_status("1001", "drafted", draft="我自己改的", edited=1)
    assert c.get("/api/comments/1001").json()["via"]["edited"] is True


# ---- 评论列表：按作品筛选 ----

def test_comments_can_be_filtered_by_post():
    engine, store, c = platform()
    ids = [r["id"] for r in c.get("/api/comments", params={"tab": "all", "post": "export_B"}).json()["items"]]
    assert ids == ["1006"]
    assert c.get("/api/comments", params={"tab": "all"}).json()["total"] == 6


# ---- 线索：跟进状态和备注 ----

def test_a_lead_can_be_marked_followed_up_with_a_note():
    engine, store, c = platform()
    assert store.get("1003")["lead"] == "intent"
    assert engine.snapshot()["summary"]["leads_open"] == 1
    r = c.post("/api/comments/1003/lead", json={"status": "done", "note": "已加微信，周五回访"}, headers=H)
    assert r.status_code == 200 and r.json()["lead_status"] == "done" and r.json()["note"] == "已加微信，周五回访"
    assert engine.snapshot()["summary"]["leads_open"] == 0
    assert c.post("/api/comments/1003/lead", json={"status": "bogus"}, headers=H).status_code == 400
    assert c.post("/api/comments/1003/lead", json={"note": "x" * 501}, headers=H).status_code == 400
    r = c.post("/api/comments/1003/lead", json={"status": ""}, headers=H)       # 改回未跟进，备注不动
    assert r.json()["lead_status"] == "" and r.json()["note"] == "已加微信，周五回访"


def test_lead_export_includes_follow_up_status_and_note():
    engine, store, c = platform()
    c.post("/api/comments/1003/lead", json={"status": "done", "note": "=已加微信"}, headers=H)
    text = c.get("/api/export.csv", params={"scope": "leads"}).content.decode("utf-8-sig")
    assert "跟进" in text.splitlines()[0] and "已跟进" in text and "'=已加微信" in text


# ---- 追问：标为已处理 ----

def followup_client():
    client = DemoClient(NOON)
    top = client.comments["export_A"][4]            # 1005：号主回过，粉丝又追问
    top["levelTwoComment"] = top["levelTwoComment"] + [client._c("2002", "小陈", "那具体怎么操作？", NOON - 50)]
    client.posts[0]["commentCount"] += 1
    return client


def test_a_follow_up_can_be_acknowledged_and_stays_quiet_until_the_fan_writes_again():
    client = followup_client()
    engine, store, c = platform(client=client)
    store.set_status("1005", "sent", sent_at=NOON - 100)       # 当作是平台回的
    engine.sync_now()
    assert store.get("1005")["followup"] == 1 and engine.snapshot()["summary"]["followup"] == 1
    r = c.post("/api/comments/1005/ack", headers=H)
    assert r.status_code == 200 and r.json()["followup"] is False
    engine.sync_now()                                           # 再同步：还是那一条追问，不重新冒出来
    assert store.get("1005")["followup"] == 0
    top = client.comments["export_A"][4]
    top["levelTwoComment"] = top["levelTwoComment"] + [client._c("2003", "小陈", "在吗？", NOON - 10)]
    client.posts[0]["commentCount"] += 1
    engine.sync_now()                                           # 粉丝又说了一句：重新提醒
    assert store.get("1005")["followup"] == 1


# ---- 批量操作 ----

def test_batch_skip_and_batch_approve():
    engine, store, c = platform()
    assert {r["comment_id"] for r in store.by_status("drafted")} == {"1001", "1003"}
    r = c.post("/api/comments/batch", json={"ids": ["1001", "nope", "1004"], "action": "approve"}, headers=H)
    assert r.status_code == 200 and r.json() == {"done": 1, "failed": 2}
    assert store.get("1001")["status"] == "approved"
    r = c.post("/api/comments/batch", json={"ids": ["1003"], "action": "skip"}, headers=H)
    assert r.json() == {"done": 1, "failed": 0} and store.get("1003")["status"] == "skipped"
    assert c.post("/api/comments/batch", json={"ids": ["1003"], "action": "delete"}, headers=H).status_code == 400
    assert c.post("/api/comments/batch", json={"ids": ["x"] * 501, "action": "skip"}, headers=H).status_code == 400


def test_batch_approve_leaves_out_replies_being_rewritten():
    engine, store, c = platform()
    seen = {}

    def slow(system, user):
        seen["r"] = c.post("/api/comments/batch", json={"ids": ["1001"], "action": "approve"}, headers=H).json()
        return "新的回复"

    service.regenerate(store, engine.cfg(), slow, "1001", "short")
    assert seen["r"] == {"done": 0, "failed": 1} and store.get("1001")["status"] == "drafted"


# ---- 状态：界面要显示的运行信息 ----

def test_state_reports_what_the_shell_needs():
    engine, store, c = platform("delay")
    s = c.get("/api/state").json()
    assert s["summary"]["status"]["approved"] == 2
    assert s["queue"][0]["content"] and s["queue"][0]["draft"] == "谢谢"      # 时间轴上直接能看到评论和回复
    assert set(s["limits"]) == {"per_hour", "per_day", "min_delay_sec", "max_delay_sec"}        # 没有静默时段了
    assert s["engine"]["next_sync_at"] > NOON and s["engine"]["interval"] == 300


WEBUI = Path(__file__).resolve().parent.parent / "sph_reply" / "webui"


def accounts_page_script() -> str:
    """pages.js 里账号页那一段（前面的小工具和 VIEWS.accounts）：到「这个号的设置」页为止。"""
    text = (WEBUI / "pages.js").read_text(encoding="utf-8")
    start = text.index("const MODE_NAME = ")
    assert start < text.index("VIEWS.accounts = {")
    return text[start:text.index("VIEWS['account-settings'] = {", start)]


def test_accounts_page_uses_overview_once():
    """账号页整页只读 /api/accounts/overview：不再逐号请求 /stats、/settings，也不另外读用户清单。"""
    page = accounts_page_script()
    reads = re.findall(r"api\('GET',\s*'([^']*)'", page)
    assert reads == ["/accounts/overview"]
    assert "prefetch() { return ['/accounts/overview']; }" in page          # 和读状态并行先发出去
    calls = re.findall(r"api\('(?:GET|POST|PUT|DELETE)',\s*([^,)]*)", page)
    assert calls and not [c for c in calls if "/stats" in c or "/settings" in c]
    assert "/admin/users" not in page and "eachLimited" not in page
    # 单号暂停、同步的回应直接换掉那一张卡（不重读）；其余操作后只重读总览（fresh=1）
    assert "this.replace(entry)" in page and "query({fresh: fresh ? 1 : ''})" in page


def test_accounts_page_has_tabs_filters_views_and_batch():
    """页面结构的关键入口：两个标签、平台／分组单选、宫格／列表切换、批量接口、记住选择、表头 scope。"""
    page = accounts_page_script()
    for needle in ("role: 'tablist'", "role: 'tab'", "role: 'tabpanel'", "role: 'radiogroup'", "'aria-pressed'",
                   "scope: 'col'", "scope: 'row'", "'/accounts/batch'", "'/remark'", "'/groups'", "ACC_PREFS",
                   "localStorage", "'选择「' + name + '」'", "还没有账号", "没有符合条件的账号", "清除筛选",
                   "max-width: 767px", "setTimeout(() => { this.q = ", "'/groups/order'", "checkTight()",
                   "scrollPaddingTop"):
        assert needle in page, needle
    # 用户内容只用 textContent
    assert "innerHTML" not in (WEBUI / "pages.js").read_text(encoding="utf-8")


def test_scan_dialog_reloads_qr_when_version_changes():
    """平台换码（qr_version 变了）就重新取图，图片网址带 ?v=版本号。"""
    app = (WEBUI / "app.js").read_text(encoding="utf-8")
    assert "qrVer = st.qr_version" in app and "qr.png?v=' + qrVer" in app
    assert "qr.dataset.v !== String(qrVer)" in app


def test_shell_uses_the_server_account_state():
    """B-M1：外壳（账号切换器、账号设置页页头、导航数字）的账号状态改用服务端的 state，文字和账号页共用 core.js 的
    ACC_STATE 一套（正常／需要重新扫码／别的程序在管／需要处理／已暂停）；导航数字只算「需要重新扫码」，
    和账号页左栏、「N 个需要重新扫码」同一个口径。"""
    core = (WEBUI / "core.js").read_text(encoding="utf-8")
    app = (WEBUI / "app.js").read_text(encoding="utf-8")
    pages = (WEBUI / "pages.js").read_text(encoding="utf-8")
    views = (WEBUI / "views.js").read_text(encoding="utf-8")
    assert "const ACC_STATE = {" in core and "const ACC_STATE" not in pages      # 只有一份
    for label in ("'正常'", "'需要重新扫码'", "'别的程序在管'", "'需要处理'", "'已暂停'"):
        assert label in core, label
    assert "let key = entry.state;" in core and "const needsScan = " in core
    assert "const gone = list.filter(needsScan).length;" in app                 # 导航数字
    assert "x.account.login_required" not in app                                # 外壳不再自己推「登录失效」
    assert app.count("acctState(x).label") == 2 and "acctState(cur)" in app     # 账号切换器
    assert "const status = x ? acctState(x) : null;" in pages                   # 账号设置页页头
    assert "needsScan(ac)" in views


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node：只做上面的静态检查")
def test_shell_account_state_behaviour_in_node():
    """在 node 里直接跑 core.js 的 acctState／needsScan（不碰页面）：有 state 照 state；只有账号表记着要扫码
    （引擎还没发现）也算要重新扫码；没有 state 的旧回应按服务端同样的优先顺序推。"""
    script = r"""
const fs = require('fs'), vm = require('vm');
const box = {console, window: {}, document: {addEventListener() {}}, navigator: {}, location: {}, setTimeout, clearTimeout};
vm.createContext(box);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8') + '\n;this.out = {acctState, needsScan};', box);
const {acctState, needsScan} = box.out;
const cases = [
  [{state: 'attention', account: {}, engine: {paused: true}}, 'attention', '需要处理', false],
  [{state: 'login_required', account: {login_required: false}, engine: {}}, 'login_required', '需要重新扫码', true],
  [{state: 'ok', account: {login_required: true}, engine: {}}, 'ok', '正常', false],
  [{state: 'elsewhere', account: {managed_elsewhere: true}, engine: {}}, 'elsewhere', '别的程序在管', false],
  [{account: {login_required: true, managed_elsewhere: true}, engine: {}}, 'login_required', '需要重新扫码', true],
  [{account: {managed_elsewhere: true}, engine: {paused: true}}, 'elsewhere', '别的程序在管', false],
  [{account: {}, engine: {paused: true}}, 'paused', '已暂停', false],
  [{state: 'weird', account: {}}, 'ok', '正常', false],
];
const got = cases.map(([e]) => { const s = acctState(e); return [s.key, s.label, needsScan(e), s.tone]; });
process.stdout.write(JSON.stringify({got, want: cases.map(c => [c[1], c[2], c[3]])}));
"""
    r = subprocess.run(["node", "-e", script, str(WEBUI / "core.js")], capture_output=True, text=True,
                       encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert [g[:3] for g in out["got"]] == out["want"]
    assert all(g[3] in ("jade", "rose", "amber", "slate") for g in out["got"])


def test_rescan_from_the_shell_follows_the_role():
    """B-M2：横幅和回复框里的「重新扫码」按 /api/state 里的 role 传 operator：运营人看到「扫到别的号不会绑定」，
    和后端的「只更新指定号」一致（账号页本来就这样传）。"""
    app = (WEBUI / "app.js").read_text(encoding="utf-8")
    views = (WEBUI / "views.js").read_text(encoding="utf-8")
    pages = (WEBUI / "pages.js").read_text(encoding="utf-8")
    assert "App.openScan({account: x.account, returnTo: e.currentTarget, operator: x.role === 'operator'})" in app
    assert "App.openScan({account: ac.account, returnTo: e.currentTarget, operator: ac.role === 'operator'})" in views
    assert "operator: x.role === 'operator'" in pages
    assert "扫到别的号不会绑定，也不会改动这个号。" in app
    # 每个打开扫码框去更新已有号的地方都带了 operator（新绑定的不用）
    rescans = re.findall(r"App\.openScan\(\{account: [^}]*\}\)", app + views + pages)
    assert rescans and all("operator:" in call for call in rescans), rescans


def test_accounts_page_ignores_late_overview_after_leaving():
    """B-M3：离开账号页后还没回来的总览请求不能再动页面：unmount 让 seq 作废、标记已离开；render、updateSticky、
    load、refresh 都先看还在不在这一页；scroll-padding-top 只在挂着时设，卸载时还原成进来前的值。"""
    page = accounts_page_script()
    unmount = page[page.index("  unmount() {"):page.index("  update(params) {")]
    assert "this.mounted = false;" in unmount and "++this.seq;" in unmount
    assert "scrollPaddingTop = this.prevScrollPad || ''" in unmount
    mount = page[page.index("  mount(root, params) {"):page.index("  unmount() {")]
    assert "this.mounted = true;" in mount and "this.prevScrollPad = document.documentElement.style.scrollPaddingTop;" in mount
    assert "if (!this.pageEl || !this.mounted) return;" in page                 # render
    sticky = page[page.index("  updateSticky() {"):page.index("  skeleton() {")]
    assert sticky.index("if (!this.mounted) return;") < sticky.index("scrollPaddingTop")
    load = page[page.index("  async load(fresh) {"):page.index("  // ---- 骨架")]
    assert "if (!this.mounted) return;" in load and load.count("if (seq !== this.seq) return;") == 2
    assert "if (!this.mounted || !this.data || !st || this.loading) return;" in page    # refresh


def test_all_the_new_interface_files_are_served():
    engine, store, c = platform()
    page = c.get("/").text
    for name in ("app.css", "core.js", "views.js", "pages.js", "app.js"):
        assert f"/static/{name}" in page
        r = c.get(f"/static/{name}")
        assert r.status_code == 200 and len(r.content) > 500
    assert c.get("/static/secret.py").status_code == 404


# ---- 账号设置页：页面同步卡片按平台显示 ----

@pytest.fixture
def ws(tmp_path):
    from test_web_accounts import World
    return World(tmp_path)


def test_account_settings_view_for_kuaishou(ws):
    """快手号（用页面读评论）的设置回应：page_based 为真，并带平台；视频号号 page_based 为假。页面靠这两项给同步卡片换名字。"""
    ks, _ = ws.storage.upsert_account("kuaishou", "ks_p1", "快手号", "", NOON, owner_id=ws.alice)
    alice = ws.client("alice")
    got = alice.get(f"/api/accounts/{ks}/settings").json()
    assert got["page_based"] is True and got["platform"] == "kuaishou"
    assert alice.get(f"/api/accounts/{ws.a1}/settings").json()["platform"] == "channels"


def test_page_interval_error_names_no_platform(ws):
    """页面同步间隔填 30 秒（低于 60）：400，错误里是「页面同步间隔」，不带平台名。"""
    ks, _ = ws.storage.upsert_account("kuaishou", "ks_p2", "快手号", "", NOON, owner_id=ws.alice)
    r = ws.client("alice").put(f"/api/accounts/{ks}/settings", json={"overrides": {"sync": {"page_interval_seconds": 30}}}, headers=H)
    assert r.status_code == 400, r.text
    assert "页面同步间隔" in r.json()["error"] and "小红书" not in r.json()["error"]


def page_sync_text_in_node(platforms: list) -> list:
    """在 node 里只跑 pages.js 里的 PAGE_SYNC 表和 pageSyncText 函数（不碰页面），返回每个平台的文字。"""
    text = (WEBUI / "pages.js").read_text(encoding="utf-8")
    start = text.index("const PAGE_SYNC = {")
    end = text.index("\n}\n", text.index("function pageSyncText(", start)) + 2
    script = "const vm = require('vm'); const box = {}; vm.createContext(box);\n" \
             "vm.runInContext(process.argv[1] + ';this.f = pageSyncText;', box);\n" \
             "process.stdout.write(JSON.stringify(JSON.parse(process.argv[2]).map(p => box.f(p))));"
    r = subprocess.run(["node", "-e", script, text[start:end], json.dumps(platforms)], capture_output=True, text=True,
                       encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")
def test_page_sync_card_text_follows_the_platform():
    """小红书号的卡片文字和原来一字不差；快手号换成「快手」「作品」、不写每页几条；表里没有的平台用通用写法、不报错。"""
    xhs, ks, other, bili = page_sync_text_in_node(["xiaohongshu", "kuaishou", "taobao", "bilibili"])
    assert xhs == {"title": "小红书同步",
                   "interval": "每次同步都要在服务器上打开小红书网页，太勤容易被平台当成异常，最少 60 秒。",
                   "pages": "每篇笔记评论区最多读几页", "pagesUnit": "页", "pagesHint": "每页 10 条；更早的评论读不到。"}
    assert ks == {"title": "快手同步",
                  "interval": "每次同步都要在服务器上打开快手网页，太勤容易被平台当成异常，最少 60 秒。",
                  "pages": "每个作品评论区最多读几页", "pagesUnit": "页", "pagesHint": "更早的评论读不到。"}
    assert other["title"] == "页面同步" and other["pages"] == "每个作品评论区最多读几页" and "每页" not in other["pagesHint"]
    assert bili["title"] == "哔哩哔哩同步" and bili["pages"] == "每个作品评论区最多读几页" and "每页 20 条" in bili["pagesHint"]
    assert other["pagesUnit"] == bili["pagesUnit"] == "页"


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")
def test_page_sync_card_text_for_heybox():
    """小黑盒每次都读全所有页评论，sync.comment_pages 管的是每楼楼中楼最多展开几次：标题、单位、说明都照这个写。"""
    (hb,) = page_sync_text_in_node(["heybox"])
    assert hb["title"] == "小黑盒同步" and "打开小黑盒网页" in hb["interval"]
    assert hb["pages"] == "每楼楼中楼最多展开几次" and hb["pagesUnit"] == "次"
    assert "每次都读全" in hb["pagesHint"] and "10 条" in hb["pagesHint"] and "更早的评论读不到" not in hb["pagesHint"]
