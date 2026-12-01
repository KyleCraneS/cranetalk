import json
import random
import time

import pytest
import requests

from sph_reply import service
from sph_reply.client import BASE, AuthExpired, ChannelsClient, ChannelsError
from sph_reply.cli import main
from sph_reply.config import load_config
from sph_reply.demo import DemoClient
from sph_reply.store import Store

DAY_NOON = int(time.mktime((2026, 11, 11, 12, 0, 0, 0, 0, -1)))


def cfg(mode="review"):
    c = load_config()
    c["reply"]["mode"] = mode
    c["reply"]["fallback_templates"] = ["谢谢"]
    c["filter"]["flag_keywords"] = ["多少钱"]
    c["limits"].update(min_delay_sec=0, max_delay_sec=0)
    c["sync"]["max_comment_age_days"] = 7       # 演示数据里有更早的评论：这些测试要的是「只回最近 7 天」
    return c


def run_send(client, store, c, **kw):
    return service.send(client, store, c, sleep=lambda s: None, clock=lambda: DAY_NOON,
                        rng=random.Random(0), **kw)


# ---- service ----

def test_sync_classifies_demo_comments():
    client, store = DemoClient(DAY_NOON), Store()
    r = service.sync(client, store, cfg(), now=DAY_NOON)
    assert r == {"posts": 3, "fetched": 2, "new": 6, "pending": 1, "skipped": 4, "flagged": 1, "closed": 0, "revived": 0,
                 "leads": 0} | {"bad": 0, "failed": [], "error": "", "error_code": None}
    assert store.get("1001")["status"] == "pending"
    assert store.get("1003")["status"] == "flagged"
    assert store.get("1001")["video_title"] == "三分钟看懂基金定投"


def test_sync_twice_adds_nothing():
    client, store = DemoClient(DAY_NOON), Store()
    service.sync(client, store, cfg(), now=DAY_NOON)
    assert service.sync(client, store, cfg(), now=DAY_NOON)["new"] == 0


def test_review_mode_does_not_send_until_approved():
    client, store, c = DemoClient(DAY_NOON), Store(), cfg("review")
    service.sync(client, store, c, now=DAY_NOON)
    assert service.draft(store, c, None, now=DAY_NOON)["drafted"] == 1
    assert run_send(client, store, c)["sent"] == 0 and client.sent == []
    store.set_status("1001", "approved")
    assert run_send(client, store, c)["sent"] == 1
    assert client.sent == [("export_A", "1001", "谢谢")]
    assert store.get("1001")["status"] == "sent"


def test_auto_mode_sends_without_approval_and_never_twice():
    client, store, c = DemoClient(DAY_NOON), Store(), cfg("auto")
    service.sync(client, store, c, now=DAY_NOON)
    service.draft(store, c, None, now=DAY_NOON)
    run_send(client, store, c)
    service.sync(client, store, c, now=DAY_NOON)
    service.draft(store, c, None, now=DAY_NOON)
    run_send(client, store, c)
    assert len(client.sent) == 1


def test_draft_keeps_pending_when_ai_fails():
    client, store, c = DemoClient(DAY_NOON), Store(), cfg()

    def boom(system, user):
        raise RuntimeError("timeout")

    service.sync(client, store, c, now=DAY_NOON)
    assert service.draft(store, c, boom)["errors"] == 1
    assert store.get("1001")["status"] == "pending"


def seed_approved(store, n):
    for i in range(n):
        store.add(comment_id=f"k{i}", export_id="e", video_title="t", nickname="n", content="内容",
                  created_at=DAY_NOON, status="approved", reason="", raw={"commentId": f"k{i}"},
                  seen_at=DAY_NOON + i)
        store.set_status(f"k{i}", "approved", draft="谢谢")


def test_send_stops_at_hourly_cap():
    client, store, c = DemoClient(DAY_NOON), Store(), cfg()
    c["limits"]["per_hour"] = 2
    seed_approved(store, 5)
    r = run_send(client, store, c)
    assert r["sent"] == 2 and "每小时" in r["stopped"]
    assert len(store.by_status("approved")) == 3


def test_send_respects_max_count_and_also_sends_at_night():
    client, store, c = DemoClient(DAY_NOON), Store(), cfg()
    seed_approved(store, 3)
    assert run_send(client, store, c, max_count=1)["sent"] == 1
    night = DAY_NOON + 14 * 3600                                    # 凌晨两点：没有静默时段，照常发
    r = service.send(client, store, c, sleep=lambda s: None, clock=lambda: night)
    assert r["sent"] == 2 and "静默" not in r["stopped"]


def test_send_marks_failed_and_reraises_auth():
    store, c = Store(), cfg()
    seed_approved(store, 2)

    class Bad(DemoClient):
        def reply(self, export_id, comment, content):
            raise ChannelsError("拒絕", code=1)

    r = run_send(Bad(DAY_NOON), store, c)
    assert r["failed"] == 2 and len(store.by_status("failed")) == 2

    store2 = Store()
    seed_approved(store2, 1)

    class Expired(DemoClient):
        def reply(self, export_id, comment, content):
            raise AuthExpired("失效")

    with pytest.raises(AuthExpired):
        run_send(Expired(DAY_NOON), store2, c)
    assert store2.get("k0")["status"] == "approved"


# ---- client ----

class FakeResp:
    def __init__(self, payload, status=200):
        self.payload, self.status = payload, status

    def raise_for_status(self):
        if self.status >= 400:
            raise requests.HTTPError(str(self.status))

    def json(self):
        if self.payload is None:
            raise ValueError("no json")
        return self.payload


class FakeHttp:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.cookies = requests.cookies.RequestsCookieJar()

    def post(self, url, **kw):
        self.calls.append((url, kw))
        return self.responses.pop(0)


def ok(data):
    return FakeResp({"errCode": 0, "data": data})


def test_reply_request_shape():
    http = FakeHttp([ok({})])
    c = ChannelsClient(http=http)
    c.finder_username = "v2_me@finder"
    raw = {"commentId": "c9", "commentContent": "你好"}
    c.reply("exp1", raw, "谢谢")
    url, kw = http.calls[0]
    assert url == BASE + "/comment/create_comment"
    body = kw["json"]
    assert body["replyCommentId"] == body["rootCommentId"] == "c9"
    assert body["content"] == "谢谢" and body["exportId"] == "exp1" and body["comment"] == raw
    assert body["_log_finder_id"] == "v2_me@finder" and body["clientId"]
    assert "verify" not in kw


def test_list_calls_send_json_with_real_booleans():
    http = FakeHttp([ok({"list": [{"exportId": "e1"}]}), ok({"comment": [{"commentId": "1"}]}),
                     FakeResp({"errCode": 0, "data": None})])
    c = ChannelsClient(http=http)
    assert c.list_posts(5) == [{"exportId": "e1"}]
    assert http.calls[0][1]["json"]["pageSize"] == 5
    assert http.calls[0][1]["json"]["onlyUnread"] is False
    assert c.list_comments("e1") == [{"commentId": "1"}]
    body = http.calls[1][1]["json"]
    assert body["exportId"] == "e1" and body["commentSelection"] is False
    assert "data" not in http.calls[1][1]
    assert c.list_comments("e2") == []


def test_list_comments_follows_pages():
    http = FakeHttp([
        ok({"comment": [{"commentId": "1"}], "lastBuff": "b1", "downContinueFlag": "1"}),
        ok({"comment": [{"commentId": "2"}], "lastBuff": "b2", "downContinueFlag": "0"}),
    ])
    c = ChannelsClient(http=http)
    assert [x["commentId"] for x in c.list_comments("e")] == ["1", "2"]
    assert http.calls[1][1]["json"]["lastBuff"] == "b1"


def test_errors_are_wrapped():
    c = ChannelsClient(http=FakeHttp([FakeResp({"errCode": 300334, "errMsg": "not login"})]))
    with pytest.raises(ChannelsError) as e:
        c.list_posts()
    assert e.value.code == 300334
    with pytest.raises(ChannelsError):
        ChannelsClient(http=FakeHttp([FakeResp(None)])).list_posts()
    with pytest.raises(ChannelsError):
        ChannelsClient(http=FakeHttp([FakeResp({}, status=500)])).list_posts()


def test_login_flow_saves_and_reloads_session(tmp_path):
    f = tmp_path / "data" / "session.json"
    http = FakeHttp([
        ok({"token": "tok"}),
        ok({"status": 0, "acctStatus": 0}),
        ok({"status": 5, "acctStatus": 1}),
        ok({"status": 1, "acctStatus": 1}),
        ok({"finderUser": {"finderUsername": "v2_me@finder", "nickname": "我"}}),
        ok({"uin": 12345}),
    ])
    http.cookies.set("sessionid", "abc")
    c = ChannelsClient(f, http=http)
    states = [s for s, _ in c.login_steps(sleep=lambda s: None)]
    assert states == ["QR", "WAITING_SCAN", "SCANNED", "SUCCESS"]
    assert http.calls[1][1]["params"]["token"] == "tok"
    saved = json.loads(f.read_text(encoding="utf-8"))
    assert saved["cookies"] == {"sessionid": "abc"} and saved["uin"] == "12345"

    http2 = FakeHttp([ok({"finderUser": {"finderUsername": "v2_me@finder", "nickname": "我"}}),
                      ok({"uin": 12345})])
    c2 = ChannelsClient(f, http=http2)
    assert c2.load_session() is True
    assert c2.nickname == "我" and http2.cookies.get("sessionid") == "abc"


def test_expired_session_raises_auth_expired(tmp_path):
    f = tmp_path / "session.json"
    f.write_text(json.dumps({"cookies": {"a": "b"}}), encoding="utf-8")
    c = ChannelsClient(f, http=FakeHttp([FakeResp({"errCode": 300334, "errMsg": "x"})]))
    with pytest.raises(AuthExpired):
        c.load_session()
    assert ChannelsClient(tmp_path / "nope.json", http=FakeHttp([])).load_session() is False


def test_login_no_account_keeps_polling_then_succeeds():
    http = FakeHttp([
        ok({"token": "tok"}),
        ok({"status": 5, "acctStatus": 2}),
        ok({"status": 5, "acctStatus": 2}),
        ok({"status": 1, "acctStatus": 1}),
        ok({"finderUser": {"finderUsername": "v2_me@finder", "nickname": "我"}}),
        ok({"uin": 1}),
    ])
    states = [s for s, _ in ChannelsClient(http=http).login_steps(sleep=lambda s: None)]
    assert states == ["QR", "NO_ACCOUNT", "SUCCESS"]


def test_login_times_out():
    http = FakeHttp([ok({"token": "tok"})] + [ok({"status": 0, "acctStatus": 0})] * 5)
    states = [s for s, _ in ChannelsClient(http=http).login_steps(
        sleep=lambda s: None, poll_interval=1, max_wait=3)]
    assert states == ["QR", "WAITING_SCAN", "TIMEOUT"]


def test_login_expired_qr_stops():
    http = FakeHttp([ok({"token": "tok"}), ok({"status": 4, "acctStatus": 0})])
    states = [s for s, _ in ChannelsClient(http=http).login_steps(sleep=lambda s: None)]
    assert states == ["QR", "EXPIRED"]


# ---- 同一份数据只允许一个常驻进程 ----

def test_only_one_long_running_instance_per_data_dir(tmp_path):
    from sph_reply.cli import AlreadyRunning, acquire_lock
    first = acquire_lock(tmp_path / "x.lock")
    with pytest.raises(AlreadyRunning):
        acquire_lock(tmp_path / "x.lock")
    first.close()
    acquire_lock(tmp_path / "x.lock").close()


def test_cli_send_refuses_while_the_platform_is_running(tmp_path, capsys):
    from sph_reply.cli import acquire_lock
    lock = acquire_lock(tmp_path / "data" / "demo.db.lock")
    try:
        assert main(["--dir", str(tmp_path), "--demo", "send"]) == 1
        assert "正在运行" in capsys.readouterr().out
    finally:
        lock.close()


# ---- cli (demo) ----

def test_cli_demo_end_to_end(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("SPH_AI_API_KEY", raising=False)
    monkeypatch.setattr(time, "localtime", lambda *a: time.struct_time((2026, 11, 11, 12, 0, 0, 2, 315, 0)))
    (tmp_path / "config.toml").write_text("[sync]\nmax_comment_age_days = 7\n", encoding="utf-8")   # 演示数据里有更早的评论
    base = ["--dir", str(tmp_path), "--demo"]
    assert main(base + ["sync"]) == 0
    assert main(base + ["send"]) == 0
    assert "没有待发送" in capsys.readouterr().out
    assert main(base + ["redraft"]) == 0
    assert "重新拟稿 2 条：待确认 2" in capsys.readouterr().out
    assert main(base + ["approve", "1001"]) == 0
    assert main(base + ["edit", "1003", "欢迎关注后面的视频哦"]) == 0
    assert main(base + ["send"]) == 0
    assert "已发送 2 条" in capsys.readouterr().out
    assert main(base + ["status"]) == 0
    assert "已发送：2" in capsys.readouterr().out
    assert main(base + ["export", "--out", str(tmp_path / "o.csv")]) == 0
    assert "1001" in (tmp_path / "o.csv").read_text(encoding="utf-8-sig")
