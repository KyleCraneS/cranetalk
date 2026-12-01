"""评论 id 里带 / = + @（抖音的 id 就这样）时，所有评论接口都要能命中，而不是框架层 404。"""
import json
import shutil
import subprocess
import urllib.parse
from pathlib import Path

import pytest

from sph_reply.web import create_app  # noqa: F401
from test_web_accounts import H, NOON, World

WEBUI = Path(__file__).resolve().parent.parent / "sph_reply" / "webui"
WEIRD = "@ab/cd+ef=="
LONG = "@xl5f0ALTE718vHzf17/yz864sR7WHhspLt6qJTJbbwROvdAfDz8aEYi2MT/y+c=="
NO_COMMENT = "这条评论不存在"


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def put(w, aid, cid, status="pending"):
    ok = w.storage.view(aid).add(comment_id=cid, export_id="exp_w", video_title="视频", nickname="粉丝", content="好看",
                                 created_at=NOON - 100, status=status, reason="", raw={}, seen_at=NOON,
                                 replies=[])
    assert ok


def url(aid, cid, tail=""):
    return f"/api/accounts/{aid}/comments/{urllib.parse.quote(cid, safe='')}{tail}"


def test_detail_with_slash_plus_equals(w):
    c = w.client("alice")
    for cid in (WEIRD, LONG, "plain1"):
        put(w, w.a1, cid)
        r = c.get(url(w.a1, cid))
        assert r.status_code == 200, (cid, r.text)
        assert r.json()["id"] == cid and r.json()["content"] == "好看"


def test_missing_id_gives_no_comment_not_framework_404(w):
    c = w.client("alice")
    for cid in ("@no/such+id==", "nope"):
        r = c.get(url(w.a1, cid))
        assert r.status_code == 404 and r.json() == {"error": NO_COMMENT}, r.text
        r = c.post(url(w.a1, cid, "/skip"), headers=H)          # 动作接口原本就回 400 + 同一句话
        assert r.status_code in (400, 404) and r.json() == {"error": NO_COMMENT}, r.text


def test_actions_hit_the_right_comment(w):
    c = w.client("alice")
    put(w, w.a1, WEIRD)
    put(w, w.a1, "other")
    r = c.post(url(w.a1, WEIRD, "/draft"), json={"text": "谢谢"}, headers=H)
    assert r.status_code == 200 and r.json()["id"] == WEIRD and r.json()["draft"] == "谢谢", r.text
    assert c.post(url(w.a1, WEIRD, "/hold"), headers=H).json()["status"] == "drafted"
    assert c.post(url(w.a1, WEIRD, "/skip"), headers=H).json()["status"] == "skipped"
    assert w.status(w.a1, "other") == "pending"
    r = c.post(url(w.a1, WEIRD, "/lead"), json={"status": "hot"}, headers=H)
    assert r.status_code in (200, 400) and r.status_code != 404, r.text
    r = c.post(url(w.a1, WEIRD, "/ack"), headers=H)
    assert r.status_code != 405, r.text
    r = c.post(url(w.a1, WEIRD, "/regenerate"), json={"instruction": "短一点"}, headers=H)
    assert r.status_code != 405 and r.json().get("error") != NO_COMMENT, r.text


def test_send_with_weird_id_reaches_the_service(w):
    c = w.client("alice")
    put(w, w.a1, WEIRD)
    r = c.post(url(w.a1, WEIRD, "/send"), json={"text": "谢谢你呀"}, headers=H)
    assert r.json().get("error") != NO_COMMENT and r.status_code != 405, r.text
    assert [s[1] for s in w.sent(w.a1)] in ([WEIRD], []), w.sent(w.a1)


def test_ids_that_look_like_a_suffix_or_fixed_path(w):
    """id 本身以动作名结尾也不会被吞：路径按最后一段后缀拆。固定路径 approve-all 仍是批准全部。"""
    c = w.client("alice")
    put(w, w.a1, "x/draft")
    r = c.get(url(w.a1, "x/draft"))
    assert r.status_code == 200 and r.json()["id"] == "x/draft", r.text
    r = c.post(f"/api/accounts/{w.a1}/comments/approve-all", headers=H)
    assert r.status_code == 200 and "count" in r.json(), r.text


def test_batch_with_weird_ids(w):
    c = w.client("alice")
    put(w, w.a1, WEIRD)
    put(w, w.a1, LONG)
    r = c.post("/api/comments/batch", json={"action": "skip", "ids": [
        {"account_id": w.a1, "comment_id": WEIRD}, {"account_id": w.a1, "comment_id": LONG}]}, headers=H)
    assert r.status_code == 200 and r.json() == {"done": 2, "failed": 0}, r.text
    assert w.status(w.a1, WEIRD) == "skipped" and w.status(w.a1, LONG) == "skipped"


def test_frontend_encodes_comment_ids():
    core = (WEBUI / "core.js").read_text(encoding="utf-8")
    assert "encodeURIComponent(cid)" in core
    import re
    for name in ("app.js", "views.js", "pages.js"):
        text = (WEBUI / name).read_text(encoding="utf-8")
        assert not re.search(r"/comments/'\s*\+\s*(?!encodeURIComponent)", text), name


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")
def test_fmt_time_shows_year_when_not_this_year():
    script = r"""
const fs = require('fs'), vm = require('vm');
const box = {console, window: {}, document: {addEventListener() {}}, navigator: {}, location: {}, setTimeout, clearTimeout};
vm.createContext(box);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8') + '\n;this.out = {fmtTime};', box);
const t = (y, m, d, h, mi) => new Date(y, m - 1, d, h, mi).getTime() / 1000;
const now = t(2026, 11, 16, 12, 0);
const cases = [
  [t(2026, 11, 16, 8, 38), now], [t(2026, 11, 15, 8, 38), now], [t(2025, 11, 17, 8, 38), now],
  [t(2025, 12, 31, 23, 59), t(2026, 1, 1, 0, 5)], [t(2026, 1, 1, 0, 1), t(2026, 1, 1, 12, 0)],
  [t(2026, 1, 1, 0, 1), t(2025, 12, 31, 12, 0)], [0, now],
];
process.stdout.write(JSON.stringify(cases.map(([ts, n]) => box.out.fmtTime(ts, n))));
"""
    r = subprocess.run(["node", "-e", script, str(WEBUI / "core.js")], capture_output=True, text=True,
                       encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == ["08:38", "11-15 08:38", "2025-11-17 08:38", "2025-12-31 23:59",
                                    "00:01", "2026-01-01 00:01", ""]


def test_legacy_single_account_routes_take_weird_ids():
    from sph_reply.config import load_config
    from sph_reply.demo import DemoClient
    from sph_reply.engine import Engine
    from sph_reply.store import Store
    from fastapi.testclient import TestClient
    cfg = load_config()
    cfg["limits"].update(min_delay_sec=0, max_delay_sec=0)
    store = Store()
    engine = Engine(store, cfg, client=DemoClient(NOON), completer=None, clock=lambda: NOON, spawn=lambda fn: fn())
    c = TestClient(create_app(engine, allowed_hosts={"testserver"}))
    assert store.add(comment_id=WEIRD, export_id="e", video_title="v", nickname="n", content="好看", created_at=NOON - 5,
                     status="pending", reason="", raw={}, seen_at=NOON)
    q = urllib.parse.quote(WEIRD, safe="")
    assert c.get(f"/api/comments/{q}").json()["id"] == WEIRD
    r = c.post(f"/api/comments/{q}/draft", json={"text": "谢谢"}, headers=H)
    assert r.status_code == 200 and r.json()["draft"] == "谢谢", r.text
    assert c.post(f"/api/comments/{q}/skip", headers=H).json()["status"] == "skipped"
    assert c.get("/api/comments/@no/such==").status_code == 404
    assert c.post("/api/comments/approve-all", headers=H).status_code == 200


def test_views_use_the_shared_year_aware_day_label():
    views = (WEBUI / "views.js").read_text(encoding="utf-8")
    assert "dateOf(" not in views and "dayLabel(r.created_at, App.now())" in views and "dayLabel(p.create_time || p.time" in views


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")
def test_day_label_and_post_name_in_node():
    """「TA 以前说过」的日期和无标题作品名：今年 11-17，去年带年份；postName 直接用 views.js 里的那一行。"""
    script = r"""
const fs = require('fs'), vm = require('vm');
const box = {console, window: {}, document: {addEventListener() {}}, navigator: {}, location: {}, setTimeout, clearTimeout};
vm.createContext(box);
const line = fs.readFileSync(process.argv[2], 'utf8').split('\n').find(l => l.startsWith('const postName'));
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8') + '\n' + line + '\n;this.out = {dayLabel, postName};', box);
box.App = {now: () => new Date(2026, 10, 16, 12, 0).getTime() / 1000};
const t = (y, m, d) => new Date(y, m - 1, d, 8, 38).getTime() / 1000;
const {dayLabel, postName} = box.out;
const now = box.App.now();
process.stdout.write(JSON.stringify([dayLabel(t(2026, 11, 17), now), dayLabel(t(2025, 11, 17), now),
  dayLabel(t(2025, 12, 31), t(2026, 1, 1)), dayLabel(t(2026, 1, 1), t(2025, 12, 31)),
  postName({create_time: t(2026, 11, 17)}), postName({create_time: t(2025, 11, 17)}), postName({title: '好'}), postName(null)]));
"""
    r = subprocess.run(["node", "-e", script, str(WEBUI / "core.js"), str(WEBUI / "views.js")], capture_output=True,
                       text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == ["11-17", "2025-11-17", "2025-12-31", "2026-01-01", "11-17 发布的作品（无标题）",
                                    "2025-11-17 发布的作品（无标题）", "好", "无标题的作品"]


def test_mark_sent_path_with_slash_in_id(w):
    c = w.client("alice")
    put(w, w.a1, WEIRD, status="failed")
    w.storage.view(w.a1).set_status(WEIRD, "failed", reason="结果未确认：x", sent_by="manual")
    r = c.post(url(w.a1, WEIRD, "/mark-sent"), headers=H)
    assert r.status_code == 200 and r.json()["id"] == WEIRD and r.json()["status"] == "sent", r.text
