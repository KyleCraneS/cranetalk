import time

import pytest
from fastapi.testclient import TestClient

from sph_reply.config import load_config
from sph_reply.demo import DemoClient
from sph_reply.engine import Engine
from sph_reply.store import Store
from sph_reply.web import create_app

NOON = int(time.mktime((2026, 11, 11, 12, 0, 0, 0, 0, -1)))
H = {"X-Requested-With": "sph-reply"}


@pytest.fixture
def ctx():
    """核准模式、演示数据已同步：1001、1003 各有一条待确认的回复「谢谢」。"""
    cfg = load_config()
    cfg["reply"].update(mode="review", fallback_templates=["谢谢"])
    cfg["limits"].update(min_delay_sec=0, max_delay_sec=0)
    store = Store()
    engine = Engine(store, cfg, client=DemoClient(NOON), completer=None, clock=lambda: NOON,
                    spawn=lambda fn: fn())
    engine.tick()
    return TestClient(create_app(engine, allowed_hosts={"testserver"})), engine, store


def test_state_reports_account_mode_and_counts(ctx):
    c, _, _ = ctx
    s = c.get("/api/state").json()
    assert s["account"]["nickname"] == "演示账号" and s["mode"] == "review" and s["now"] == NOON
    assert s["summary"]["status"]["drafted"] == 2 and s["summary"]["todo"] == 2
    assert "sk-" not in str(s) and "api_key" not in str(s)


def test_comment_list_and_detail(ctx):
    c, _, _ = ctx
    items = c.get("/api/comments", params={"tab": "todo"}).json()["items"]
    assert [i["id"] for i in items] == ["1003", "1001"]
    assert items[0]["draft"] == "谢谢" and items[0]["post"]["title"] == "三分钟看懂基金定投"
    assert c.get("/api/comments/1005").json()["replies"][0]["is_self"] is True
    assert c.get("/api/comments/nope").status_code == 404
    assert c.get("/api/comments", params={"tab": "bad"}).status_code == 400
    assert [i["id"] for i in c.get("/api/comments", params={"tab": "all", "q": "定投"}).json()["items"]] == ["1001"]


def test_send_publishes_the_edited_text_once(ctx):
    c, engine, _ = ctx
    r = c.post("/api/comments/1001/send", json={"text": "谢谢你呀"}, headers=H)
    assert r.status_code == 200 and r.json()["status"] == "sent" and r.json()["draft"] == "谢谢你呀"
    assert engine.client.sent == [("export_A", "1001", "谢谢你呀")]
    again = c.post("/api/comments/1001/send", json={"text": "再来"}, headers=H)
    assert again.status_code == 400 and "已经回复过" in again.json()["error"]
    assert c.post("/api/comments/1003/send", json={"text": "  "}, headers=H).status_code == 400
    assert len(engine.client.sent) == 1


def test_draft_skip_approve_all_and_hold(ctx):
    c, _, store = ctx
    assert c.post("/api/comments/1001/draft", json={"text": "改过的"}, headers=H).json()["draft"] == "改过的"
    assert c.post("/api/comments/1003/skip", headers=H).json()["status"] == "skipped"
    assert c.post("/api/comments/approve-all", headers=H).json() == {"count": 1}
    assert store.get("1001")["status"] == "approved"
    assert c.post("/api/comments/1001/hold", headers=H).json()["status"] == "drafted"
    assert c.post("/api/comments/nope/skip", headers=H).status_code == 400


def test_regenerate_needs_ai(ctx):
    c, _, _ = ctx
    r = c.post("/api/comments/1001/regenerate", json={"instruction": "short"}, headers=H)
    assert r.status_code == 400 and "配置 AI" in r.json()["error"]


def test_settings_roundtrip_validation_and_effect(ctx):
    c, engine, _ = ctx
    view = c.get("/api/settings").json()
    assert view["settings"]["reply"]["mode"] == "review" and view["ai"]["configured"] is False
    assert "api_key_env" not in str(view)
    r = c.put("/api/settings", json={"reply": {"mode": "delay", "delay_minutes": 3}}, headers=H)
    assert r.status_code == 200 and r.json()["settings"]["reply"]["delay_minutes"] == 3
    assert engine.cfg()["reply"]["mode"] == "delay"
    bad = c.put("/api/settings", json={"reply": {"mode": "yolo"}}, headers=H)
    assert bad.status_code == 400 and "回复模式" in bad.json()["error"]
    bad = c.put("/api/settings", json={"limits": {"min_delay_sec": 50, "max_delay_sec": 10}}, headers=H)
    assert bad.status_code == 400 and engine.cfg()["limits"]["max_delay_sec"] == 0
    assert c.put("/api/settings", json={"ai": {"model": "x"}}, headers=H).status_code == 400


def test_rules_quick_replies_and_examples(ctx):
    c, _, _ = ctx
    r = c.post("/api/rules", json={"keywords": "多少钱，价格", "answers": ["一百块起"], "mode": "exact"}, headers=H)
    assert r.status_code == 200
    rid = r.json()["id"]
    assert c.get("/api/rules").json()["items"][0]["keywords"] == ["多少钱", "价格"]
    assert c.put(f"/api/rules/{rid}", json={"enabled": False}, headers=H).json()["enabled"] is False
    assert c.post("/api/rules", json={"keywords": "", "answers": ["x"]}, headers=H).status_code == 400
    assert c.post("/api/rules", json={"keywords": "a", "answers": [], "mode": "ai"}, headers=H).status_code == 400
    assert c.post("/api/rules", json={"keywords": "a", "answers": ["x"], "mode": "zzz"}, headers=H).status_code == 400
    assert c.delete(f"/api/rules/{rid}", headers=H).status_code == 200
    assert c.delete(f"/api/rules/{rid}", headers=H).status_code == 404

    q = c.post("/api/quick-replies", json={"text": "感谢支持"}, headers=H).json()
    assert c.get("/api/quick-replies").json()["items"][0]["text"] == "感谢支持"
    assert c.post("/api/quick-replies", json={"text": "  "}, headers=H).status_code == 400
    assert c.delete(f"/api/quick-replies/{q['id']}", headers=H).status_code == 200

    c.post("/api/comments/1001/send", json={"text": "我自己写的"}, headers=H)
    examples = c.get("/api/examples").json()["items"]
    assert examples[0]["reply"] == "我自己写的"
    assert c.delete(f"/api/examples/{examples[0]['id']}", headers=H).status_code == 200
    assert c.get("/api/examples").json()["items"] == []


def test_try_reply_uses_rules_and_requires_text(ctx):
    c, _, _ = ctx
    c.post("/api/rules", json={"keywords": "多少钱", "answers": ["一百块起"], "mode": "exact"}, headers=H)
    assert c.post("/api/try", json={"comment": "多少钱"}, headers=H).json() == {
        "outcome": "reply", "text": "一百块起", "via": "rule"}
    assert c.post("/api/try", json={"comment": ""}, headers=H).status_code == 400


def test_pause_and_sync(ctx):
    c, engine, _ = ctx
    assert c.post("/api/pause", json={"paused": True}, headers=H).json()["engine"]["paused"] is True
    assert engine.paused is True
    assert c.post("/api/sync", headers=H).status_code == 200


def test_posts_events_and_csv(ctx):
    c, _, _ = ctx
    posts = c.get("/api/posts").json()["items"]
    assert len(posts) == 3 and {"title", "read_count", "replied", "open"} <= posts[0].keys()
    assert isinstance(c.get("/api/events").json()["items"], list)
    r = c.get("/api/export.csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    text = r.content.decode("utf-8-sig")
    assert "小王" in text and text.splitlines()[0].startswith("评论ID")
    assert "小王" not in c.get("/api/export.csv", params={"scope": "leads"}).content.decode("utf-8-sig")


def test_stats_endpoint_returns_the_trend_series(ctx):
    c, _, _ = ctx
    stats = c.get("/api/stats", params={"days": 7}).json()
    assert len(stats["days"]) == 7 and len(stats["hours"]) == 24
    assert stats["days"][-1]["new"] == 4          # 演示数据里今天有 4 条粉丝评论（不算自己发的、不算 20 天前的）
    assert {"median_response_sec", "top_fans"} <= stats.keys()
    assert len(c.get("/api/stats", params={"days": 9999}).json()["days"]) == 90


def test_requests_from_other_sites_are_refused(ctx):
    c, engine, _ = ctx
    assert c.post("/api/pause", json={"paused": True}).status_code == 403
    evil = {**H, "Origin": "https://evil.example"}
    assert c.post("/api/pause", json={"paused": True}, headers=evil).status_code == 403
    assert c.get("/api/state", headers={"Host": "evil.example"}).status_code == 403
    assert engine.paused is False
    same = {**H, "Origin": "http://testserver"}
    assert c.post("/api/pause", json={"paused": True}, headers=same).status_code == 200


def test_login_expiry_becomes_401(ctx):
    c, engine, _ = ctx
    engine.login_required = True
    r = c.post("/api/comments/1001/send", json={"text": "你好"}, headers=H)
    assert r.status_code == 401 and r.json()["login_required"] is True


def test_login_endpoints_when_login_is_not_available(ctx):
    c, _, _ = ctx
    assert c.get("/api/login/status").json()["state"] == "IDLE"
    assert c.post("/api/login/start", headers=H).status_code == 400
    assert c.get("/api/login/qr.png").status_code == 404


def test_page_and_assets_are_served(ctx):
    c, _, _ = ctx
    page = c.get("/")
    assert page.status_code == 200 and "CraneTalk" in page.text
    assert page.headers["cache-control"] == "no-store"
    assert c.get("/static/app.js").status_code == 200 and c.get("/static/app.css").status_code == 200
    assert c.get("/static/app.js").headers["content-type"].startswith("text/javascript")
    assert c.get("/static/nope.js").status_code == 404
    assert c.get("/static/../web.py").status_code == 404


def test_running_app_keeps_serving_the_page_it_started_with(ctx, tmp_path, monkeypatch):
    from sph_reply import web
    ui = tmp_path / "webui"
    ui.mkdir()
    for name in ("index.html", "app.js", "app.css"):
        (ui / name).write_text("第一版 " + name, encoding="utf-8")
    monkeypatch.setattr(web, "UI_DIR", ui)
    _, engine, _ = ctx
    c = TestClient(create_app(engine, allowed_hosts={"testserver"}))
    (ui / "app.js").write_text("改到一半的第二版", encoding="utf-8")
    assert c.get("/static/app.js").text == "第一版 app.js" and c.get("/").text == "第一版 index.html"


def test_malformed_body_gets_a_plain_error(ctx):
    c, _, _ = ctx
    r = c.post("/api/pause", json={"paused": "也许"}, headers=H)
    assert r.status_code == 400 and "error" in r.json()
