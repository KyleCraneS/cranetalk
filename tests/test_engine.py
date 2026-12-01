import time

import pytest

from sph_reply.client import AuthExpired, ChannelsError, RiskControl
from sph_reply.config import load_config
from sph_reply.demo import DemoClient
from sph_reply.engine import Engine
from sph_reply.store import Store

NOON = int(time.mktime((2026, 11, 11, 12, 0, 0, 0, 0, -1)))
HOOK = {"notify": {"webhook_url": "https://example.com/hook"}}


class Clock:
    def __init__(self, now=NOON):
        self.now = now

    def __call__(self):
        return self.now


def make(mode="delay", client=None, age=7, **kw):
    """演示数据 + 假时钟。同步间隔 5 分钟、发送间隔固定 30 秒、延迟 10 分钟、不接 AI。"""
    cfg = load_config()
    cfg["reply"].update(mode=mode, delay_minutes=10, fallback_templates=["谢谢"])
    cfg["limits"].update(min_delay_sec=30, max_delay_sec=30)
    cfg["run"].update(interval_seconds=300, keepalive_seconds=120)
    cfg["sync"]["max_comment_age_days"] = age       # 演示数据里有更早的评论：旧测试要「只回最近 7 天」
    clock, store, notes = Clock(), Store(), []
    engine = Engine(store, cfg, client=client or DemoClient(NOON), completer=None, clock=clock,
                    notifier=lambda url, text: notes.append(text), spawn=lambda fn: fn(), **kw)
    return engine, store, clock, notes


def test_first_tick_syncs_and_schedules_replies():
    engine, store, clock, _ = make("delay")
    engine.tick()
    assert store.get("1001")["status"] == "approved" and store.get("1001")["send_after"] == NOON + 600
    snap = engine.snapshot()
    assert snap["engine"]["last_sync_at"] == NOON and snap["engine"]["next_sync_at"] == NOON + 300
    assert snap["mode"] == "delay" and snap["delay_minutes"] == 10
    assert snap["account"] == {"nickname": "演示账号", "login_required": False}
    assert [q["id"] for q in snap["queue"]] == ["1001", "1003"]
    assert snap["ai"]["configured"] is False


def test_due_replies_go_out_one_at_a_time_with_spacing():
    engine, store, clock, _ = make("delay")
    engine.tick()
    clock.now = NOON + 600
    engine.tick()
    assert len(engine.client.sent) == 1
    clock.now = NOON + 615
    engine.tick()
    assert len(engine.client.sent) == 1           # 30 秒的间隔还没到
    clock.now = NOON + 631
    engine.tick()
    assert len(engine.client.sent) == 2 and store.get("1001")["sent_by"] == "auto"


def test_paused_engine_keeps_syncing_sends_nothing_and_resume_gives_a_grace_period():
    engine, store, clock, _ = make("auto")
    engine.set_paused(True)
    engine.tick()
    assert store.get("1001")["status"] == "approved" and engine.client.sent == []
    clock.now = NOON + 1000
    engine.set_paused(False)
    assert store.get("1001")["send_after"] == NOON + 1060 and store.get_setting("paused") is False
    engine.tick()
    assert engine.client.sent == []
    clock.now = NOON + 1060
    engine.tick()
    assert len(engine.client.sent) == 1


def test_start_paused_is_not_saved():
    engine, store, _, _ = make("auto", start_paused=True)
    assert engine.paused is True and store.get_setting("paused", None) is None


def test_automatic_sending_runs_at_midnight_too():
    """没有静默时段：半夜照常自动发（以前 23 点到 8 点不发）。"""
    engine, store, clock, _ = make("auto")
    clock.now = NOON + 12 * 3600
    engine.tick()
    assert engine.client.sent and engine.snapshot()["engine"]["blocked"] == ""
    assert "quiet_start" not in engine.snapshot()["limits"]


def test_manual_send_works_while_paused():
    engine, store, clock, _ = make("review")
    engine.set_paused(True)
    clock.now = NOON + 12 * 3600
    engine.tick()
    engine.send_manual("1001", "谢谢你")
    assert store.get("1001")["status"] == "sent" and store.get("1001")["sent_by"] == "manual"


def test_three_send_failures_in_a_row_pause_the_engine_and_notify():
    class Bad(DemoClient):
        def reply(self, export_id, comment, content):
            raise ChannelsError("后台拒绝", code=1)

    engine, store, clock, notes = make("auto", client=Bad(NOON))
    store.set_setting("overrides", HOOK)
    engine.tick()
    store.add(comment_id="x3", export_id="export_A", video_title="t", nickname="n", content="再来一条",
              created_at=NOON, status="approved", reason="", raw={"commentId": "x3"}, seen_at=NOON)
    store.set_status("x3", "approved", draft="谢谢")
    for offset in (31, 62):
        clock.now = NOON + offset
        engine.tick()
    assert engine.paused is True and len(store.by_status("failed")) == 3
    assert any("暂停" in n for n in notes)


def test_browser_busy_on_send_puts_it_back_without_counting_a_failure():
    """M7：发送时拿不到浏览器不算失败：放回 approved，不计连续失败，不写失败原因，留一条事件；下一轮能再发。"""
    from sph_reply.client import BrowserBusyError

    class Busy(DemoClient):
        busy = True

        def reply(self, export_id, comment, content):
            self.tries = getattr(self, "tries", 0) + 1
            if self.busy:
                raise BrowserBusyError("浏览器正忙，稍后再试", code=-2)
            super().reply(export_id, comment, content)

    engine, store, clock, _ = make("auto", client=Busy(NOON))
    engine.tick()
    for step in range(1, 6):                          # 连着忙很多次也不会暂停
        clock.now = NOON + step * 31
        engine.tick()
    assert engine.client.tries >= 4
    row = store.get("1001")
    assert row["status"] == "approved" and not row["reason"]
    assert engine.fail_streak == 0 and engine.paused is False and not store.by_status("failed")
    assert any("浏览器正忙，下一轮再发" in e["message"] for e in store.events())
    engine.client.busy = False
    clock.now += 31
    engine.tick()
    assert store.get("1001")["status"] == "sent"


def test_refusing_because_the_comment_already_has_replies_does_not_count_toward_the_streak():
    """F4：因为评论已有回复而拒发，不累计连续失败（否则 3 条就暂停整个号）。其他失败照旧累计。"""
    from sph_reply.client import RepliesUnreadable

    class Refuse(DemoClient):
        def reply(self, export_id, comment, content):
            raise RepliesUnreadable("这条已经有回复，看不到是谁回的，请到抖音里查看", code=-2)

    engine, store, clock, _ = make("auto", client=Refuse(NOON))
    engine.tick()
    for n in range(3, 8):
        store.add(comment_id=f"x{n}", export_id="export_A", video_title="t", nickname="n", content="再来一条",
                  created_at=NOON, status="approved", reason="", raw={"commentId": f"x{n}"}, seen_at=NOON)
        store.set_status(f"x{n}", "approved", draft="谢谢")
    for step in range(1, 8):
        clock.now = NOON + step * 31
        engine.tick()
    assert len(store.by_status("failed")) >= 4          # 都记成了失败（带原因，转人工）
    assert engine.fail_streak == 0 and engine.paused is False
    assert "已经有回复" in store.by_status("failed")[0]["reason"]


def test_browser_busy_while_syncing_is_not_mistaken_for_a_lost_login():
    """同步时 HTTP 读失败、页面又 BrowserBusy：这一轮跳过，号不判登录失效、不停自动回复，留一条「浏览器正忙」的记录。"""
    import requests
    from sph_reply.browser.pool import BrowserBusy
    from sph_reply.platforms.douyin import DouyinClient
    from contextlib import contextmanager

    class Http(requests.Session):
        def get(self, url, **kw):
            raise requests.ConnectionError("连不上")

    class BusyPool:
        profile_root = __import__('pathlib').Path('C:/nonexistent-profiles')

        @contextmanager
        def page(self, key, profile, cookies=None):
            raise BrowserBusy("浏览器正忙")
            yield

    client = DouyinClient(BusyPool(), http=Http(), sleep=lambda s: None)
    client.import_session({"cookies": [], "profile": "p", "uid": "U1", "nickname": "我"})
    engine, store, clock, notes = make("auto", client=client)
    engine.tick()
    assert engine.login_required is False and engine.paused is False
    assert "浏览器正忙" in engine.last_error
    assert any("浏览器正忙" in e["message"] for e in store.events())
    # check_login 自己撞浏览器忙（即使带错误码）也不算登录失效
    from sph_reply.client import BrowserBusyError
    client.check_login = lambda: (_ for _ in ()).throw(BrowserBusyError("浏览器正忙，稍后再试", code=-2))
    assert engine._session_dead() is False


def test_login_expiry_stops_everything_and_notifies_once():
    class Expired(DemoClient):
        def list_posts(self, page_size=20):
            raise AuthExpired("登录已失效，请重新扫码", code=300334)

    engine, store, clock, notes = make("auto", client=Expired(NOON))
    store.set_setting("overrides", HOOK)
    engine.tick()
    assert engine.login_required is True and engine.snapshot()["account"]["login_required"] is True
    assert len(notes) == 1 and "登录" in notes[0]
    with pytest.raises(AuthExpired):
        engine.send_manual("1001", "你好")
    with pytest.raises(AuthExpired):
        engine.sync_now()
    clock.now = NOON + 9999
    engine.tick()
    assert len(notes) == 1


def test_keepalive_pings_only_when_idle():
    pings = []

    class Pinged(DemoClient):
        def ping(self):
            pings.append(1)

    engine, _, clock, _ = make("review", client=Pinged(NOON))
    engine.tick()
    clock.now = NOON + 100
    engine.tick()
    assert pings == []
    clock.now = NOON + 125
    engine.tick()
    assert pings == [1]
    clock.now = NOON + 200
    engine.tick()
    assert pings == [1]


def test_keepalive_detects_expiry():
    class Dying(DemoClient):
        def ping(self):
            raise AuthExpired("登录已失效，请重新扫码", code=300334)

    engine, _, clock, _ = make("review", client=Dying(NOON))
    engine.tick()
    clock.now = NOON + 130
    engine.tick()
    assert engine.login_required is True


def test_backend_error_is_reported_and_retried_next_cycle():
    class Flaky(DemoClient):
        fail = True

        def list_posts(self, page_size=20):
            if self.fail:
                raise ChannelsError("网络错误")
            return super().list_posts(page_size)

    client = Flaky(NOON)
    engine, store, clock, _ = make("review", client=client)
    engine.tick()
    assert "网络错误" in engine.snapshot()["engine"]["last_error"] and engine.login_required is False
    client.fail = False
    clock.now = NOON + 300
    engine.tick()
    assert engine.snapshot()["engine"]["last_error"] == "" and store.get("1001") is not None


def test_new_items_for_a_human_trigger_one_notification():
    engine, store, clock, notes = make("review")
    store.set_setting("overrides", {**HOOK, "filter": {"flag_keywords": ["多少钱"]}})
    engine.tick()
    assert len(notes) == 1 and "1 条" in notes[0] and "老李" in notes[0]
    clock.now = NOON + 300
    engine.tick()
    assert len(notes) == 1


def test_no_webhook_means_no_notification():
    engine, store, clock, notes = make("review")
    store.set_setting("overrides", {"filter": {"flag_keywords": ["多少钱"]}})
    engine.tick()
    assert notes == []


def test_settings_saved_in_the_store_change_behaviour():
    engine, store, _, _ = make("review")
    store.set_setting("overrides", {"reply": {"mode": "auto"}})
    assert engine.cfg()["reply"]["mode"] == "auto" and engine.snapshot()["mode"] == "auto"


def test_sync_now_forces_a_full_refresh():
    engine, _, _, _ = make("review")
    engine.tick()
    calls = []
    original = engine.client.list_comments
    engine.client.list_comments = lambda export_id: calls.append(export_id) or original(export_id)
    engine.sync_now()
    assert len(calls) == 2


def test_login_flow_swaps_in_the_new_client():
    class FakeLogin:
        nickname = "新账号"
        finder_username = "v2_new@finder"

        def login_steps(self):
            yield "QR", "https://channels.weixin.qq.com/mobile/confirm_login.html?token=t"
            yield "SCANNED", "{}"
            yield "SUCCESS", "新账号"

        def list_posts(self, page_size=20):
            return []

        def list_comments(self, export_id):
            return []

    engine, _, _, _ = make("review", client_factory=FakeLogin)
    engine.login_required = True
    assert engine.login_status()["state"] == "IDLE" and engine.login_qr() is None
    engine.start_login()
    status = engine.login_status()
    assert status == {"state": "SUCCESS", "nickname": "新账号", "error": "", "has_qr": True}
    assert engine.login_qr()[:8] == b"\x89PNG\r\n\x1a\n"
    assert engine.login_required is False and engine.snapshot()["account"]["nickname"] == "新账号"


def test_login_failure_is_reported():
    class Broken:
        def login_steps(self):
            raise ChannelsError("网络错误")
            yield

    engine, _, _, _ = make("review", client_factory=Broken)
    engine.start_login()
    assert engine.login_status()["state"] == "ERROR" and "网络错误" in engine.login_status()["error"]


@pytest.mark.parametrize("outcome", ["none", "expired"])
def test_start_without_a_usable_session_asks_for_login(outcome):
    class Saved:
        def load_session(self):
            if outcome == "expired":
                raise AuthExpired("登录已失效")
            return False

    engine = Engine(Store(), load_config(), client_factory=Saved, completer=None)
    engine.start(run_thread=False)
    assert engine.login_required is True and engine.client is None
    engine.tick()       # 没登录时什么都不做，也不报错


def test_failed_notification_is_written_down_by_the_engine_thread():
    """总审修正 2：发通知的线程只管发。发失败的记录交回引擎线程写库：短命线程写库，MySQL 上每个都会多开一条连线。"""
    import threading

    cfg = load_config()
    cfg["run"].update(interval_seconds=300, keepalive_seconds=0)
    store, clock = Store(), Clock()
    store.set_setting("overrides", HOOK)
    writers = []
    original_log = store.log
    store.log = lambda level, message, ts=None: writers.append((threading.current_thread(), message)) or \
        original_log(level, message, ts)

    def failing(url, text):
        raise RuntimeError("hook down")

    def spawn(fn):                                                  # 真的开一条线程去发
        t = threading.Thread(target=fn)
        t.start()
        t.join()

    engine = Engine(store, cfg, client=DemoClient(NOON), completer=None, clock=clock, notifier=failing, spawn=spawn)
    engine.next_sync_at = NOON + 3600                               # 这几次 tick 不同步，只看记录
    engine.synced_ok = True
    engine.notify("测试通知")
    assert writers == []                                            # 发通知的线程没有写库
    engine.tick()
    failures = [(t, m) for t, m in writers if m.startswith("通知发送失败")]
    assert failures == [(threading.current_thread(), "通知发送失败：hook down")]
    assert any(e["message"] == "通知发送失败：hook down" for e in store.events())
    engine.tick()
    assert len([m for _, m in writers if m.startswith("通知发送失败")]) == 1    # 只记一次


# ---- 平台要求验证（RiskControl）：写 attention、暂停自动发送、发通知，不自动重试 ----

RISK = "平台要求验证，请到平台里手动处理"


def test_risk_control_on_send_puts_it_back_pauses_and_notifies():
    class Risky(DemoClient):
        def reply(self, export_id, comment, content):
            self.tries = getattr(self, "tries", 0) + 1
            raise RiskControl(RISK, code=-1)

    engine, store, clock, notes = make("auto", client=Risky(NOON))
    store.set_setting("overrides", HOOK)
    engine.tick()
    clock.now = NOON + 1
    engine.tick()
    assert engine.client.tries == 1
    assert store.get("1001")["status"] == "approved"                 # 没发出去：放回队列，不记失败
    assert engine.paused is True and engine.fail_streak == 0
    assert RISK in engine.last_error
    assert any(RISK in n for n in notes)
    clock.now = NOON + 400
    engine.tick()
    assert engine.client.tries == 1                                  # 不自动重试


def test_risk_control_on_sync_pauses_and_does_not_retry_every_cycle():
    class Risky(DemoClient):
        calls = 0

        def list_comments(self, export_id):
            Risky.calls += 1
            raise RiskControl(RISK, code=-1)

    Risky.calls = 0
    engine, store, clock, notes = make("review", client=Risky(NOON))
    store.set_setting("overrides", HOOK)
    engine.tick()
    assert engine.paused is True and any(RISK in n for n in notes)
    assert Risky.calls == 1                                          # 第一个作品就停，不继续打别的作品


def test_risk_control_on_keepalive_pauses_and_notifies():
    class Risky(DemoClient):
        def ping(self):
            raise RiskControl(RISK, code=-1)

    engine, store, clock, notes = make("review", client=Risky(NOON))
    store.set_setting("overrides", HOOK)
    engine.tick()
    clock.now = NOON + 130
    engine.tick()
    assert engine.paused is True and engine.login_required is False
    assert any(RISK in n for n in notes)


def test_sync_logs_how_many_old_age_skipped_comments_were_revived_and_stays_quiet_at_zero():
    engine, store, clock, _ = make("review", age=0)
    engine.tick()
    assert not any("超过天数" in e["message"] for e in store.events())
    store.add(comment_id="old1", export_id="export_A", video_title="t", nickname="粉丝", content="拍得不错呀",
              created_at=NOON - 365 * 86400, status="skipped", reason="超过 7 天", seen_at=NOON,
              raw={"commentId": "old1", "commentContent": "拍得不错呀", "commentNickname": "粉丝",
                   "commentCreatetime": NOON - 365 * 86400})
    engine.client.comments["export_A"].append(engine.client._c("old1", "粉丝", "拍得不错呀", NOON - 365 * 86400))
    clock.now = NOON + 301
    engine.tick()
    assert store.get("old1")["status"] in ("pending", "drafted")
    assert [e["message"] for e in store.events() if "超过天数" in e["message"]] == [
        "1 条评论重新处理（以前因超过天数被忽略，或已有回复、这次读到都是别人回的）"]
    clock.now = NOON + 602
    engine.tick()
    assert sum("超过天数" in e["message"] for e in store.events()) == 1


# ---- 评论里的图片（comment_images）----

class Keeper:
    def __init__(self, fail=False):
        self.jobs, self.fail = [], fail

    def keep(self, jobs):
        self.jobs.append(list(jobs))
        if self.fail:
            raise OSError("disk full")
        return len(jobs)


def test_after_a_sync_the_images_of_fetched_comments_are_kept():
    client = DemoClient(NOON)
    client.comments["export_A"][0]["images"] = ["https://p9-sign.douyinpic.com/a.webp"]
    engine, store, clock, _ = make("delay", client=client)
    engine.images = Keeper()
    engine.tick()
    assert engine.images.jobs == [[("1001", ["https://p9-sign.douyinpic.com/a.webp"])]]
    assert store.get("1001")["status"] == "approved"


def test_a_failure_while_keeping_images_does_not_break_the_sync():
    client = DemoClient(NOON)
    client.comments["export_A"][0]["images"] = ["https://p9-sign.douyinpic.com/a.webp"]
    engine, store, clock, _ = make("delay", client=client)
    engine.images = Keeper(fail=True)
    engine.tick()
    assert engine.snapshot()["engine"]["last_sync_at"] == NOON and store.get("1001")["status"] == "approved"


def test_only_a_real_account_with_an_absolute_folder_gets_an_image_keeper(tmp_path):
    cfg = load_config()
    acct = {"id": 7, "platform": "douyin", "nickname": "号"}
    cfg["comment_images"] = {"dir": str(tmp_path)}
    on = Engine(Store(), cfg, client=DemoClient(NOON), completer=None, account=acct)
    assert on.images is not None and on.images.root == tmp_path and on.images.account_id == 7
    assert Engine(Store(), cfg, client=DemoClient(NOON), completer=None).images is None          # 单账号
    assert Engine(Store(), cfg, client=DemoClient(NOON), completer=None, account=acct, demo=True).images is None
    cfg["comment_images"] = {"dir": "data/comment-images"}          # 没按项目文件夹算好的相对路径：不存
    assert Engine(Store(), cfg, client=DemoClient(NOON), completer=None, account=acct).images is None


def test_engine_tick_already_replied_skips_without_fail_streak():
    """发送前查到号主回过：关成「已在别处回复」，不算失败、不累计连续失败。"""
    from sph_reply.client import AlreadyReplied

    class Refuse(DemoClient):
        def reply(self, export_id, comment, content):
            raise AlreadyReplied("已经回复过（号主在快手里回过这条评论），这次没发", code=-2)

    engine, store, clock, _ = make("auto", client=Refuse(NOON))
    engine.tick()
    for n in range(3, 8):
        store.add(comment_id=f"x{n}", export_id="export_A", video_title="t", nickname="n", content="再来一条",
                  created_at=NOON, status="approved", reason="", raw={"commentId": f"x{n}"}, seen_at=NOON)
        store.set_status(f"x{n}", "approved", draft="谢谢")
    for step in range(1, 8):
        clock.now = NOON + step * 31
        engine.tick()
    gone = [r for r in store.by_status("skipped") if r["reason"].startswith("已在别处回复：")]
    assert len(gone) >= 4
    assert not store.by_status("failed")
    assert engine.fail_streak == 0 and engine.paused is False
