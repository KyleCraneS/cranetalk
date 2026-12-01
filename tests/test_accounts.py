"""多账号：每个账号一个引擎、账号租约、扫码绑定（AccountManager）。

全部用 SQLite Storage 与 DemoClient，spawn 同步执行、不开线程、手动 tick。
每个测试跑两次：无前缀、表名前缀 sph_（autouse 的 table_prefix 让这个文件里所有 Storage.sqlite() 都带上它）。
"""
import queue
import threading
import time

import pytest
import requests

from sph_reply import client as channels_client
from sph_reply import service
from sph_reply.accounts import CONFIG_TTL, AccountManager, ChannelsLoginDriver
from sph_reply.client import AuthExpired, ChannelsClient, ChannelsError
from sph_reply.db import DatabaseError
from sph_reply.engine import Engine
from sph_reply.config import load_config
from sph_reply.crypto import SessionCipher
from sph_reply.demo import DemoClient, DemoLoginDriver
from sph_reply.service import ActionError
from sph_reply.store import Storage

NOON = int(time.mktime((2026, 11, 11, 12, 0, 0, 0, 0, -1)))
OWNED = "这个账号已被其他用户绑定，如需转移请联系管理员"


@pytest.fixture(autouse=True, params=["", "sph_"], ids=["no-prefix", "sph_"])
def table_prefix(request, monkeypatch):
    """这个文件里的 Storage.sqlite() 默认带上这个前缀（写死表名的 SQL 在 sph_ 那一轮会 no such table）。"""
    original = Storage.sqlite.__func__
    monkeypatch.setattr(Storage, "sqlite", classmethod(
        lambda cls, path=":memory:", table_prefix=request.param: original(cls, path, table_prefix)))
    return request.param


class Clock:
    def __init__(self, now=NOON):
        self.now = now

    def __call__(self):
        return self.now


class Scanner:
    """登录器工厂：每次扫码都「扫到」现在设定的这个号。"""

    def __init__(self, uid="v2_a@finder", nickname="A号", verify=None, code=None):
        self.uid, self.nickname, self.verify, self.code = uid, nickname, verify, code
        self.drivers = []

    def __call__(self):
        driver = DemoLoginDriver(uid=self.uid, nickname=self.nickname, verify=self.verify, code=self.code)
        self.drivers.append(driver)
        return driver


class Expired(DemoClient):
    def list_posts(self, page_size=20):
        raise AuthExpired("登录已失效，请重新扫码", code=300334)


def file_cfg(mode="auto"):
    cfg = load_config()
    cfg["reply"].update(mode=mode, delay_minutes=10, fallback_templates=["谢谢"])
    cfg["limits"].update(min_delay_sec=30, max_delay_sec=30)
    cfg["run"].update(interval_seconds=300, keepalive_seconds=120)
    return cfg


def make_manager(storage, tmp_path, *, worker="w1", clock=None, scanner=None, completer=None, mode="auto"):
    return AccountManager(storage, file_cfg(mode), client_factory=lambda platform: DemoClient(NOON),
                          cipher=SessionCipher(tmp_path / "session.key"), worker_id=worker,
                          clock=clock or Clock(), spawn=lambda fn: fn(), completer=completer,
                          login_drivers={"channels": scanner or Scanner()})


def bind(storage, cipher, uid, nickname, owner, mode="auto"):
    """不走扫码，直接放一个已登录的号进库（模拟上次运行留下的账号）。"""
    aid, _ = storage.upsert_account("channels", uid, nickname, "", NOON, owner_id=owner)
    storage.save_session(aid, {"finder_username": uid, "nickname": nickname}, cipher, NOON)
    storage.set_setting(f"account:{aid}", "overrides", {"reply": {"mode": mode}})
    return aid


def blob(storage, aid):
    return storage.db.scalar(f"SELECT session_blob FROM {storage.db.t('accounts')} WHERE id = ?", (aid,))


def sent_ids(engine):
    return [s[1] for s in engine.client.sent]


def login(manager, **kw):
    lid = manager.start_login("channels", **kw)
    return lid, manager.login_status(lid)


# ---- 每个账号一个引擎 ----

def test_two_accounts_each_reply_with_their_own_client(tmp_path):
    storage = Storage.sqlite()
    m = make_manager(storage, tmp_path)
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1)
    b = bind(storage, m.cipher, "v2_b@finder", "B号", owner=2)
    m.start(run_threads=False)
    ea, eb = m.engine(a), m.engine(b)
    assert ea is not eb and ea.client is not eb.client

    ea.tick()
    assert sent_ids(ea) == ["1001"] and eb.client.sent == []
    assert storage.view(a).get("1001")["status"] == "sent" and storage.view(b).get("1001") is None
    eb.tick()
    assert sent_ids(eb) == ["1001"] and sent_ids(ea) == ["1001"]
    assert storage.view(b).get("1001")["status"] == "sent"

    snap = m.snapshot()
    assert snap["now"] == NOON and snap["demo"] is False
    accounts = {x["account"]["id"]: x for x in snap["accounts"]}
    assert accounts[a]["account"]["uid"] == "v2_a@finder" and accounts[a]["account"]["nickname"] == "A号"
    assert accounts[a]["account"]["owner_id"] == 1 and accounts[b]["account"]["owner_id"] == 2
    assert accounts[a]["account"]["status"] == "active" and accounts[a]["account"]["managed_elsewhere"] is False
    assert accounts[a]["mode"] == "auto" and accounts[a]["summary"]["status"]["sent"] == 1
    assert accounts[a]["engine"]["synced_ok"] is True


def test_login_lost_on_one_account_does_not_stop_the_other(tmp_path):
    storage = Storage.sqlite()
    m = make_manager(storage, tmp_path)
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1)
    b = bind(storage, m.cipher, "v2_b@finder", "B号", owner=1)
    m.start(run_threads=False)
    ea, eb = m.engine(a), m.engine(b)
    ea.client = Expired(NOON)

    ea.tick()
    eb.tick()
    assert ea.login_required is True and storage.get_account(a)["status"] == "login_required"
    assert eb.login_required is False and storage.get_account(b)["status"] == "active"
    assert sent_ids(eb) == ["1001"]

    accounts = {x["account"]["id"]: x["account"] for x in m.snapshot()["accounts"]}
    assert accounts[a]["login_required"] is True and accounts[a]["status"] == "login_required"
    assert accounts[b]["login_required"] is False and accounts[b]["status"] == "active"


def test_login_lost_logs_how_long_the_scan_lasted(tmp_path):
    """登录失效时记录里写明这次扫码维持了多久（使用者想知道扫一次码能用多久，用自己的数据回答）。"""
    storage = Storage.sqlite()
    m = make_manager(storage, tmp_path)
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1)          # 扫码时间 = NOON
    m.start(run_threads=False)
    e = m.engine(a)
    e.clock = lambda: NOON + 26 * 3600 + 5 * 60
    e.client = Expired(NOON)
    e.tick()
    assert e.login_required is True
    messages = [x["message"] for x in storage.events(20)]
    assert any("这次扫码维持了 26 小时 5 分" in t for t in messages), messages
    assert storage.get_account(a)["session_saved_at"] == NOON          # 扫码时间留着，账号页还能显示


def test_account_without_a_usable_session_starts_as_login_required(tmp_path):
    storage = Storage.sqlite()
    m = make_manager(storage, tmp_path)
    a, _ = storage.upsert_account("channels", "v2_a@finder", "A号", "", NOON, owner_id=1)   # 没有会话
    gone, _ = storage.upsert_account("channels", "v2_gone@finder", "解绑的号", "", NOON, owner_id=1)
    storage.set_account_status(gone, "unbound")
    m.start(run_threads=False)
    assert m.engine(a).login_required is True and storage.get_account(a)["status"] == "login_required"
    assert [x["account"]["id"] for x in m.snapshot()["accounts"]] == [a]
    assert storage.get_account(gone)["status"] == "unbound"       # 解绑的号不建引擎、不碰它的状态
    with pytest.raises(ActionError, match="找不到这个账号"):
        m.engine(gone)


# ---- 账号租约 ----

def test_second_manager_cannot_send_for_a_leased_account(tmp_path):
    storage, clock = Storage.sqlite(), Clock()
    m1 = make_manager(storage, tmp_path, worker="w1", clock=clock)
    a = bind(storage, m1.cipher, "v2_a@finder", "A号", owner=1)
    m1.start(run_threads=False)
    e1 = m1.engine(a)
    e1.tick()
    assert sent_ids(e1) == ["1001"]
    # 模拟 m1 正在发 1003：另一个程序启动时不能把它当成「发到一半被中断」
    storage.view(a).transition("1003", ("approved",), "sending")

    m2 = make_manager(storage, tmp_path, worker="w2", clock=clock)
    m2.start(run_threads=False)
    e2 = m2.engine(a)
    assert storage.view(a).get("1003")["status"] == "sending"
    storage.view(a).transition("1003", ("sending",), "approved")
    for offset in (0, 31, 600):
        clock.now = NOON + offset
        m1.renew_leases()                       # m1 一直活着（相当于它的续租线程）
        e2.tick()
    assert e2.client.sent == [] and e2.last_sync_at == 0 and e2.synced_ok is False
    with pytest.raises(ActionError, match="另一个程序正在管理这个账号"):
        e2.send_manual("1003", "你好")
    with pytest.raises(ActionError, match="另一个程序正在管理这个账号"):
        e2.sync_now()
    assert storage.view(a).get("1003")["status"] == "approved"

    assert m2.snapshot()["accounts"][0]["account"]["managed_elsewhere"] is True
    assert m1.snapshot()["accounts"][0]["account"]["managed_elsewhere"] is False
    assert storage.get_account(a)["worker_id"] == "w1"
    e1.tick()
    assert sent_ids(e1) == ["1001", "1003"]


def test_lease_expires_and_can_be_taken_over(tmp_path):
    storage = Storage.sqlite()
    aid, _ = storage.upsert_account("channels", "v2_a@finder", "A号", "", NOON, owner_id=1)
    assert storage.acquire_lease(aid, "w1", 1000, 90) is True
    assert storage.acquire_lease(aid, "w2", 1050, 90) is False
    assert storage.acquire_lease(aid, "w1", 1060, 90) is True             # 续租：到 1150
    assert storage.acquire_lease(aid, "w2", 1150, 90) is False
    assert storage.acquire_lease(aid, "w2", 1151, 90) is True             # 过期了，别人接手
    storage.release_lease(aid, "w1")                                       # 不是自己的租约：不动
    assert storage.get_account(aid)["worker_id"] == "w2"
    storage.release_lease(aid, "w2")
    assert storage.get_account(aid)["worker_id"] is None
    assert storage.acquire_lease(aid, "w1", 1152, 90) is True

    storage, clock = Storage.sqlite(), Clock()
    m1 = make_manager(storage, tmp_path, worker="w1", clock=clock)
    a = bind(storage, m1.cipher, "v2_a@finder", "A号", owner=1)
    m1.start(run_threads=False)
    m2 = make_manager(storage, tmp_path, worker="w2", clock=clock)
    m2.start(run_threads=False)
    e1, e2 = m1.engine(a), m2.engine(a)
    clock.now = NOON + 91                       # m1 停了（没再续租），租约过期
    e2.tick()
    assert sent_ids(e2) == ["1001"] and storage.get_account(a)["worker_id"] == "w2"
    e1.tick()
    assert e1.client.sent == [] and e1.last_sync_at == 0
    assert m1.snapshot()["accounts"][0]["account"]["managed_elsewhere"] is True


def test_login_and_engines_run_on_real_threads(tmp_path):
    storage = Storage.sqlite()
    m = AccountManager(storage, file_cfg(), client_factory=lambda platform: DemoClient(NOON),
                       cipher=SessionCipher(tmp_path / "session.key"), worker_id="w1", clock=Clock(),
                       completer=None, login_drivers={"channels": Scanner("v2_t@finder", "线程号")})
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1)
    m.start(run_threads=True)
    try:
        lid = m.start_login("channels", owner_id=1)
        deadline = time.monotonic() + 10
        while m.login_status(lid)["state"] not in ("ok", "error") and time.monotonic() < deadline:
            time.sleep(0.01)
        st = m.login_status(lid)
        assert st["state"] == "ok", st
        assert {x["account"]["id"] for x in m.snapshot()["accounts"]} == {a, st["account_id"]}
        assert m.engine(st["account_id"]).snapshot()["account"]["managed_elsewhere"] is False
    finally:
        m.stop()
    assert storage.get_account(a)["worker_id"] is None


def test_stop_releases_the_leases(tmp_path):
    storage = Storage.sqlite()
    m = make_manager(storage, tmp_path)
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1)
    m.start(run_threads=True)
    assert storage.get_account(a)["worker_id"] == "w1"
    m.stop()
    assert storage.get_account(a)["worker_id"] is None
    assert not m.engine(a)._thread.is_alive()                         # 等引擎线程结束了才放租约
    assert m.engine(a).snapshot()["account"]["managed_elsewhere"] is True


# ---- 扫码绑定 ----

def test_relogin_same_uid_updates_instead_of_adding(tmp_path):
    storage, clock, scanner = Storage.sqlite(), Clock(), Scanner("v2_a@finder", "A号")
    m = make_manager(storage, tmp_path, clock=clock, scanner=scanner)
    m.start(run_threads=False)
    _, st = login(m, owner_id=1)
    assert st["state"] == "ok" and st["note"] == "" and st["nickname"] == "A号"
    a = st["account_id"]
    e = m.engine(a)
    storage.set_setting(f"account:{a}", "overrides", {"reply": {"mode": "auto"}})
    m.invalidate_config(a)
    e.tick()
    assert sent_ids(e) == ["1001"]
    e.client = Expired(NOON)
    clock.now = NOON + 300
    e.tick()
    assert e.login_required is True and storage.get_account(a)["status"] == "login_required"

    scanner.nickname = "A号改名"
    _, st = login(m, account_id=a, owner_id=1)
    assert st["state"] == "ok" and st["account_id"] == a and st["note"] == "" and st["nickname"] == "A号改名"
    assert [x["id"] for x in storage.list_accounts(include_unbound=True)] == [a]
    acct = storage.get_account(a)
    assert acct["nickname"] == "A号改名" and acct["status"] == "active" and acct["owner_id"] == 1
    assert storage.load_session(a, m.cipher)["nickname"] == "A号改名"
    # 同一个引擎，重设成「登录后先全量同步、同步成功前不自动发」
    assert m.engine(a) is e and e.login_required is False and not isinstance(e.client, Expired)
    assert e.synced_ok is False and e.next_sync_at == 0 and e.cycle == 0
    assert m.snapshot()["accounts"][0]["account"]["nickname"] == "A号改名"
    e.tick()
    assert e.synced_ok is True


def test_relogin_with_a_different_account_does_not_overwrite(tmp_path):
    storage, clock, scanner = Storage.sqlite(), Clock(), Scanner("v2_a@finder", "A号")
    m = make_manager(storage, tmp_path, clock=clock, scanner=scanner)
    m.start(run_threads=False)
    _, st = login(m, owner_id=1)
    a = st["account_id"]
    m.engine(a).client = Expired(NOON)
    m.engine(a).tick()
    saved = blob(storage, a)

    scanner.uid, scanner.nickname = "v2_b@finder", "B号"
    _, st = login(m, account_id=a, owner_id=1)
    assert st["state"] == "ok"
    b = st["account_id"]
    assert b != a
    assert st["note"] == "你扫的是「B号」，已更新到这个账号；原来的账号仍需重新扫码"
    acct_a = storage.get_account(a)
    assert acct_a["uid"] == "v2_a@finder" and acct_a["nickname"] == "A号" and acct_a["status"] == "login_required"
    assert blob(storage, a) == saved                                  # A 的会话没被 B 的盖掉
    assert storage.load_session(a, m.cipher)["finder_username"] == "v2_a@finder"
    acct_b = storage.get_account(b)
    assert acct_b["uid"] == "v2_b@finder" and acct_b["owner_id"] == 1 and acct_b["status"] == "active"
    assert storage.load_session(b, m.cipher)["finder_username"] == "v2_b@finder"
    assert m.engine(a).login_required is True and m.engine(b).login_required is False


def test_binding_someone_elses_account_is_refused(tmp_path):
    storage, scanner = Storage.sqlite(), Scanner("v2_x@finder", "X号")
    m = make_manager(storage, tmp_path, scanner=scanner)
    m.start(run_threads=False)
    _, st = login(m, owner_id=1)
    x = st["account_id"]
    saved = blob(storage, x)

    _, st = login(m, owner_id=2)
    assert st["state"] == "error" and st["error"] == OWNED and st["account_id"] is None
    acct = storage.get_account(x)
    assert acct["owner_id"] == 1 and acct["status"] == "active"
    assert blob(storage, x) == saved                                  # 没存别人扫到的 cookie
    assert [s["account"]["id"] for s in m.snapshot()["accounts"]] == [x]
    assert len(storage.list_accounts(include_unbound=True)) == 1
    assert scanner.drivers[-1].closed is True

    with pytest.raises(ActionError, match="找不到这个账号"):
        m.start_login("channels", account_id=x, owner_id=2)          # 别人的号不能指定更新
    with pytest.raises(ActionError, match="找不到这个账号"):
        m.start_login("channels", account_id=999, owner_id=1)
    lid = m.start_login("channels", account_id=x)                    # 管理员／命令行（owner_id=None）可以
    assert m.login_status(lid)["state"] == "ok" and storage.get_account(x)["owner_id"] == 1


def count_rows(storage, table, aid):
    return storage.db.scalar(f"SELECT COUNT(*) FROM {storage.db.t(table)} WHERE account_id = ?", (aid,))


def test_unbound_account_goes_to_the_new_owner(tmp_path):
    storage, scanner = Storage.sqlite(), Scanner("v2_x@finder", "X号")
    m = make_manager(storage, tmp_path, scanner=scanner)
    m.start(run_threads=False)
    _, st = login(m, owner_id=1)
    x = st["account_id"]
    # 前一个擁有者给这个号设的东西：人设、模式、专属规则和快捷回复、暂停；另有历史评论和范例
    storage.set_setting(f"account:{x}", "overrides", {"reply": {"mode": "auto", "persona": "A给这个号的人设"}})
    m.invalidate_config(x)
    view = storage.view(x)
    view.rule_add(["定投"], ["A的专属答案"], now=NOON)
    view.quick_add("A的快捷回复", now=NOON)
    view.example_add("评论", "A改过的回复", now=NOON)
    m.engine(x).tick()
    m.set_paused(x, True)
    history = len(view.all())
    assert history > 0
    m.unbind(x)

    _, st = login(m, owner_id=2)
    assert st["state"] == "ok" and st["account_id"] == x and st["note"] == ""
    acct = storage.get_account(x)
    assert acct["owner_id"] == 2 and acct["status"] == "active"
    assert len(storage.view(x).all()) == history                      # 历史跟着号走
    assert len(storage.view(x).examples()) == 1
    # A 留下的这个号专属的设置、规则、快捷回复都清掉了；重新绑定算新绑定，先「我确认后发」
    assert storage.get_setting(f"account:{x}", "overrides") == {"reply": {"mode": "review"}}
    assert storage.get_setting(f"account:{x}", "paused") is None
    assert count_rows(storage, "rules", x) == 0 and count_rows(storage, "quick_replies", x) == 0
    assert m.engine(x).login_required is False and m.engine(x).paused is False
    assert "A给这个号的人设" not in m.engine(x).cfg()["reply"]["persona"]
    assert storage.load_session(x, m.cipher)["finder_username"] == "v2_x@finder"
    snap = m.snapshot()["accounts"]
    assert [s["account"]["owner_id"] for s in snap] == [2] and snap[0]["mode"] == "review"


def test_same_owner_rebinding_after_unbind_goes_to_review(tmp_path):
    storage, scanner = Storage.sqlite(), Scanner("v2_x@finder", "X号")
    m = make_manager(storage, tmp_path, scanner=scanner)
    m.start(run_threads=False)
    _, st = login(m, owner_id=1)
    x = st["account_id"]
    storage.set_setting(f"account:{x}", "overrides", {"reply": {"mode": "auto", "persona": "我自己的人设"}})
    storage.view(x).rule_add(["定投"], ["我的专属答案"], now=NOON)
    m.unbind(x)

    _, st = login(m, owner_id=1)
    assert st["state"] == "ok" and st["account_id"] == x
    assert storage.get_setting(f"account:{x}", "overrides") == {"reply": {"mode": "review",
                                                                          "persona": "我自己的人设"}}
    assert count_rows(storage, "rules", x) == 1
    assert m.snapshot()["accounts"][0]["mode"] == "review"


def test_new_account_starts_in_confirm_first_mode(tmp_path):
    storage, scanner = Storage.sqlite(), Scanner("v2_new@finder", "新号")
    m = make_manager(storage, tmp_path, scanner=scanner, mode="auto")
    m.start(run_threads=False)
    _, st = login(m, owner_id=1)
    aid = st["account_id"]
    assert storage.get_setting(f"account:{aid}", "overrides") == {"reply": {"mode": "review"}}
    assert m.snapshot()["accounts"][0]["mode"] == "review"
    m.engine(aid).tick()
    assert m.engine(aid).client.sent == [] and storage.view(aid).get("1001")["status"] == "drafted"

    storage.set_setting(f"account:{aid}", "overrides", {"reply": {"mode": "auto"}})
    _, st = login(m, account_id=aid, owner_id=1)
    assert st["state"] == "ok" and st["account_id"] == aid
    assert storage.get_setting(f"account:{aid}", "overrides") == {"reply": {"mode": "auto"}}


def test_douyin_and_taobao_are_not_bindable_yet(tmp_path):
    storage = Storage.sqlite()
    m = make_manager(storage, tmp_path)
    m.start(run_threads=False)
    for platform in ("douyin", "taobao"):
        with pytest.raises(ActionError, match="这个平台即将支持"):
            m.start_login(platform, owner_id=1)
    with pytest.raises(ActionError):
        m.start_login("weibo", owner_id=1)
    assert storage.list_accounts(include_unbound=True) == []


def test_unbind_keeps_history_and_stops_the_engine(tmp_path):
    storage, clock = Storage.sqlite(), Clock()
    m = make_manager(storage, tmp_path, clock=clock)
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1)
    b = bind(storage, m.cipher, "v2_b@finder", "B号", owner=1)
    m.start(run_threads=False)
    e = m.engine(a)
    e.tick()
    assert sent_ids(e) == ["1001"]
    history = len(storage.view(a).all())

    m.unbind(a)
    acct = storage.get_account(a)
    assert acct["status"] == "unbound" and acct["worker_id"] is None and acct["session_saved_at"] is None
    assert blob(storage, a) is None                                   # 会话删掉了
    assert len(storage.view(a).all()) == history and storage.view(a).get("1001")["status"] == "sent"
    assert e._stop.is_set()
    with pytest.raises(ActionError, match="找不到这个账号"):
        m.engine(a)
    assert [s["account"]["id"] for s in m.snapshot()["accounts"]] == [b]
    assert storage.view(a).get("1003")["status"] == "drafted"         # 排好的回复解绑时撤回等确认（总审修正 1）
    clock.now = NOON + 600
    storage.view(a).set_status("1003", "approved", send_after=NOON)   # 就算库里还有到期的回复
    e.tick()                                                          # 停掉的引擎再被调用也什么都不做
    assert sent_ids(e) == ["1001"] and storage.view(a).get("1003")["status"] == "approved"
    assert storage.acquire_lease(a, "w9", NOON + 600, 90) is False    # 解绑的号谁都拿不到租约
    with pytest.raises(ActionError, match="找不到这个账号"):
        m.unbind(999)


def test_pause_one_account_or_all(tmp_path):
    storage = Storage.sqlite()
    m = make_manager(storage, tmp_path)
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1)
    b = bind(storage, m.cipher, "v2_b@finder", "B号", owner=1)
    m.start(run_threads=False)
    m.set_paused(a, True)
    m.engine(a).tick()
    m.engine(b).tick()
    assert m.engine(a).client.sent == [] and sent_ids(m.engine(b)) == ["1001"]
    m.set_all_paused(True)
    assert m.engine(a).paused and m.engine(b).paused
    m.set_all_paused(False)
    assert not m.engine(a).paused and not m.engine(b).paused


# ---- 每个账号自己的人设与规则 ----

def test_each_account_uses_its_own_persona_and_rules(tmp_path):
    storage = Storage.sqlite()
    prompts = []

    def completer(system, user):
        prompts.append(system)
        return "谢谢你的支持"

    m = make_manager(storage, tmp_path, completer=completer)
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1, mode="review")
    b = bind(storage, m.cipher, "v2_b@finder", "B号", owner=2, mode="review")
    storage.set_setting(f"account:{a}", "overrides", {"reply": {"mode": "review", "persona": "我是A号的专属人设"}})
    storage.set_setting("user:2:platform:channels", "persona", "我是B号主人的人设")
    storage.view(a).rule_add(["定投"], ["A号专属答案"], mode="ai", now=NOON)
    m.start(run_threads=False)

    m.engine(a).tick()
    seen_a = list(prompts)
    prompts.clear()
    m.engine(b).tick()
    seen_b = list(prompts)
    assert seen_a and seen_b
    assert all("我是A号的专属人设" in s for s in seen_a) and any("A号专属答案" in s for s in seen_a)
    assert all("我是B号主人的人设" in s for s in seen_b)
    assert not any("我是A号的专属人设" in s or "A号专属答案" in s for s in seen_b)


# ---- 登录器：二次验证、视频号扫码 ----

class TwoStepDriver:
    """假登录器：扫码 → 要短信验证码 → 收到验证码后登录成功。"""

    def __init__(self):
        self.state = "waiting"
        self.codes = []
        self.closed = False

    def start(self):
        pass

    def qr_png(self):
        return b"png"

    def poll(self):
        if self.state == "waiting":
            self.state = "scanned"
        elif self.state == "scanned":
            self.state = "verify_required"
        elif self.state == "verify_required" and self.codes:
            self.state = "ok"
        return {"state": self.state, "verify_kind": "sms" if self.state == "verify_required" else None, "error": ""}

    def submit_verification(self, code=None, password=None):
        self.codes.append(code)

    def result(self):
        return {"uid": "v2_verify@finder", "nickname": "要验证的号", "avatar": "",
                "session_state": {"finder_username": "v2_verify@finder"}}

    def close(self):
        self.closed = True


class CommittingDriver(TwoStepDriver):
    """登录器：验证完登录成功，认领（commit）时记一笔。"""

    def __init__(self, events):
        super().__init__()
        self.events = events

    def commit(self):
        self.events.append("commit")


def test_a_rescan_closes_the_accounts_old_browser_before_the_profile_is_taken_over(tmp_path):
    """重新扫码：这个号在浏览器池里开着的旧浏览器拿的是旧登录（cookie 只在启动时写），先关掉，
    再让登录器认领资料夹；不然第一条回复又「登录已失效」。关不掉也照样登录成功。"""
    events = []

    class Releasing(DemoClient):
        def release_browser(self):
            events.append("release")
            raise RuntimeError("关不掉")

    storage, driver = Storage.sqlite(), CommittingDriver(events)
    m = AccountManager(storage, file_cfg("auto"), client_factory=lambda platform: Releasing(NOON),
                       cipher=SessionCipher(tmp_path / "session.key"), worker_id="w1", clock=Clock(),
                       spawn=lambda fn: fn(), completer=None, login_drivers={"channels": lambda: driver})
    m.start(run_threads=False)
    lid, _ = login(m, owner_id=1)
    m.submit_login_verification(lid, code="123456")
    assert m.login_status(lid)["state"] == "ok"
    assert events == ["release", "commit"]


class BrowserScanDriver(CommittingDriver):
    """浏览器扫码登录器（抖音、小红书那种）：存下的会话只有 cookie 和资料夹，没有 uid。"""

    def result(self):
        return {"uid": "v2_verify@finder", "nickname": "要验证的号", "avatar": "",
                "session_state": {"cookies": [{"name": "sessionid", "value": "new"}], "profile": ""}}


def test_a_browser_scan_tells_the_client_its_uid_so_it_closes_the_right_old_browser(tmp_path):
    """浏览器扫码存下的会话没有 uid：管理器补上这次扫到的 uid 再交给客户端、存进库。不补的话新客户端
    关旧浏览器用的 key 是「平台:没有 uid 时的资料夹」，和平时开浏览器用的「平台:<uid>」对不上，开着旧登录的
    浏览器关不掉，重新扫码后还拿旧 cookie（小红书审查发现，抖音同样）。已有 uid 的会话不动。"""
    events, cipher = [], SessionCipher(tmp_path / "session.key")

    class Releasing(DemoClient):
        def import_session(self, state):
            self.state = dict(state)

        def release_browser(self):
            events.append(("release", self.state.get("uid")))

    storage, driver = Storage.sqlite(), BrowserScanDriver(events)
    m = AccountManager(storage, file_cfg("auto"), client_factory=lambda platform: Releasing(NOON),
                       cipher=cipher, worker_id="w1", clock=Clock(),
                       spawn=lambda fn: fn(), completer=None, login_drivers={"channels": lambda: driver})
    m.start(run_threads=False)
    lid, _ = login(m, owner_id=1)
    m.submit_login_verification(lid, code="123456")
    status = m.login_status(lid)
    assert status["state"] == "ok"
    assert events == [("release", "v2_verify@finder"), "commit"]
    saved = storage.load_session(status["account_id"], cipher)
    assert saved["uid"] == "v2_verify@finder" and saved["cookies"] == [{"name": "sessionid", "value": "new"}]
    # 会话里已经有自己的 uid（视频号的 finder_username）就原样存，不多塞一个
    events.clear()
    driver.state = "waiting"
    driver.result = lambda: {"uid": "v2_verify@finder", "nickname": "要验证的号", "avatar": "",
                             "session_state": {"finder_username": "v2_verify@finder"}}
    lid, _ = login(m, owner_id=1, account_id=status["account_id"])
    m.submit_login_verification(lid, code="123456")
    assert m.login_status(lid)["state"] == "ok"
    assert storage.load_session(status["account_id"], cipher) == {"finder_username": "v2_verify@finder"}


class LingeringDriver(TwoStepDriver):
    """验证码通过后，平台还要停一会才登录好：登录器报两次 verifying 再 ok。每次 poll 记下管理器那时的状态。"""

    def __init__(self):
        super().__init__()
        self.after = ["verifying", "verifying", "ok"]
        self.seen = []
        self.manager = self.lid = None

    def poll(self):
        if not self.codes:
            return super().poll()
        self.seen.append(self.manager.login_status(self.lid)["state"])
        self.state = self.after.pop(0)
        return {"state": self.state, "verify_kind": None, "error": ""}


def test_after_the_code_the_page_keeps_showing_verifying_until_the_login_finishes(tmp_path):
    """验证码通过后登录器报 verifying：原样给页面（弹窗继续转圈），不变回 waiting（那会退回「扫码」第一步）。"""
    storage, driver = Storage.sqlite(), LingeringDriver()
    m = make_manager(storage, tmp_path, scanner=lambda: driver)
    m.start(run_threads=False)
    lid, st = login(m, owner_id=1)
    assert st["state"] == "verify_required"
    driver.manager, driver.lid = m, lid
    m.submit_login_verification(lid, code="123456")
    assert driver.seen == ["verifying", "verifying", "verifying"]
    assert m.login_status(lid)["state"] == "ok"


def test_login_waits_for_and_accepts_a_verification_code(tmp_path):
    storage, driver = Storage.sqlite(), TwoStepDriver()
    m = make_manager(storage, tmp_path, scanner=lambda: driver)
    m.start(run_threads=False)
    lid, st = login(m, owner_id=1)
    assert st["state"] == "verify_required" and st["verify_kind"] == "sms" and st["has_qr"] is True
    assert storage.list_accounts(include_unbound=True) == [] and driver.closed is False

    m.submit_login_verification(lid, code="123456")
    st = m.login_status(lid)
    assert st["state"] == "ok" and st["verify_kind"] is None and driver.codes == ["123456"]
    assert driver.closed is True
    acct = storage.get_account(st["account_id"])
    assert acct["uid"] == "v2_verify@finder" and acct["owner_id"] == 1
    assert m.engine(acct["id"]).login_required is False
    with pytest.raises(ActionError, match="现在不需要验证"):
        m.submit_login_verification(lid, code="1")
    assert not any("123456" in e["message"] for e in storage.events())      # 验证码不落地


def test_wrong_verification_code_asks_again(tmp_path):
    storage, scanner = Storage.sqlite(), Scanner("v2_v@finder", "V号", verify="sms", code="2468")
    m = make_manager(storage, tmp_path, scanner=scanner)
    m.start(run_threads=False)
    lid, st = login(m, owner_id=1)
    assert st["state"] == "verify_required" and st["verify_kind"] == "sms"
    with pytest.raises(ActionError, match="找不到这次登录"):
        m.submit_login_verification("no-such-login", code="2468")
    m.submit_login_verification(lid, code="1111")
    st = m.login_status(lid)
    assert st["state"] == "verify_required" and st["error"] and storage.list_accounts() == []
    m.submit_login_verification(lid, code="2468")
    assert m.login_status(lid)["state"] == "ok" and len(storage.list_accounts()) == 1


class ScanClient(DemoClient):
    """模拟 ChannelsClient 的扫码登录与会话导入导出。"""

    def login_steps(self, sleep=None):
        yield "QR", "https://channels.weixin.qq.com/mobile/confirm_login.html?token=t"
        yield "WAITING_SCAN", "{}"
        yield "SCANNED", "{}"
        self.finder_username, self.nickname = "v2_scan@finder", "扫码号"
        yield "SUCCESS", self.nickname

    def export_session(self):
        return {"cookies": {"sid": "c"}, "finder_username": self.finder_username, "nickname": self.nickname}

    def import_session(self, state):
        self.imported = state


def test_default_channels_login_wraps_the_scan_flow(tmp_path):
    storage = Storage.sqlite()
    m = AccountManager(storage, file_cfg(), client_factory=lambda platform: ScanClient(NOON),
                       cipher=SessionCipher(tmp_path / "session.key"), worker_id="w1", clock=Clock(),
                       spawn=lambda fn: fn(), completer=None)
    m.start(run_threads=False)
    lid, st = login(m, owner_id=1)
    assert st["state"] == "ok" and st["nickname"] == "扫码号" and st["has_qr"] is True
    assert m.login_qr(lid).startswith(b"\x89PNG")
    aid = st["account_id"]
    assert storage.get_account(aid)["uid"] == "v2_scan@finder"
    assert storage.load_session(aid, m.cipher)["cookies"] == {"sid": "c"}
    assert m.engine(aid).client.imported["finder_username"] == "v2_scan@finder"
    with pytest.raises(ActionError):
        m.login_status("no-such-login")


class FakeHttp:
    """假的 requests.Session：视频号后台的扫码登录接口一问就「已登录」。"""

    def __init__(self):
        self.cookies = requests.cookies.RequestsCookieJar()
        self.cookies.set("sid", "fake-cookie")

    def post(self, url, **kw):
        data = {
            channels_client.AUTH_LOGIN_CODE: {"token": "t"},
            channels_client.AUTH_LOGIN_STATUS: {"status": 1, "acctStatus": 1},
            channels_client.AUTH_DATA: {"finderUser": {"finderUsername": "v2_real@finder", "nickname": "真号"}},
            channels_client.HELPER_UPLOAD_PARAMS: {"uin": "123"},
        }[url[len(channels_client.BASE):]]
        return FakeResponse({"errCode": 0, "data": data})


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self.payload


def test_channels_login_never_writes_a_plaintext_session_file(tmp_path):
    storage, session_file = Storage.sqlite(), tmp_path / "session.json"
    m = AccountManager(storage, file_cfg(),
                       client_factory=lambda platform: ChannelsClient(session_file, http=FakeHttp()),
                       cipher=SessionCipher(tmp_path / "session.key"), worker_id="w1", clock=Clock(),
                       spawn=lambda fn: fn(), completer=None)
    _, st = login(m, owner_id=1)
    assert st["state"] == "ok" and st["nickname"] == "真号"
    assert not session_file.exists() and not list(tmp_path.glob("session.json*"))   # 明文 cookie 不落地
    assert storage.load_session(st["account_id"], m.cipher)["cookies"] == {"sid": "fake-cookie"}
    assert "fake-cookie" not in str(blob(storage, st["account_id"]))


# ---- 扫码：微信下没有视频号、换一张二维码 ----

class NoAccountClient(DemoClient):
    """扫码的微信下没有视频号：后台先回 NO_ACCOUNT（status 5、acctStatus 2），号主在手机上选好号后才 SUCCESS。"""

    def login_steps(self, sleep=None):
        yield "QR", "https://channels.weixin.qq.com/mobile/confirm_login.html?token=t"
        yield "WAITING_SCAN", "{}"
        yield "NO_ACCOUNT", "{}"
        self.finder_username, self.nickname = "v2_pick@finder", "选好的号"
        yield "SUCCESS", self.nickname


def test_channels_scan_without_a_channels_account_is_its_own_state():
    """线上：用没有视频号的微信扫码，界面一直停在「已扫码，请在手机上点确认登录」。
    NO_ACCOUNT 要单独报出来（界面才能说清楚），但不算结束：号主选号时也可能先回这个状态。"""
    driver = ChannelsLoginDriver(lambda: NoAccountClient(NOON))
    driver.start()
    assert driver.qr_png().startswith(b"\x89PNG")
    assert [driver.poll()["state"] for _ in range(3)] == ["waiting", "no_account", "ok"]


class StatusHttp:
    """假的视频号后台：扫码状态一直是给定的 (status, acctStatus)，记下问了几次。"""

    def __init__(self, status=0, acct=0):
        self.cookies = requests.cookies.RequestsCookieJar()
        self.status, self.acct, self.asked = status, acct, 0

    def post(self, url, **kw):
        path = url[len(channels_client.BASE):].split("?")[0]
        if path == channels_client.AUTH_LOGIN_CODE:
            return FakeResponse({"errCode": 0, "data": {"token": "t"}})
        self.asked += 1
        return FakeResponse({"errCode": 0, "data": {"status": self.status, "acctStatus": self.acct}})


def test_channels_login_poll_returns_soon_when_interrupted(tmp_path):
    """视频号登录器的 poll() 要等到后台状态变了才返回（最多 5 分钟）：换二维码、取消时要能马上叫停，
    不然旧二维码还在后台一直问。"""
    http = StatusHttp(0, 0)
    driver = ChannelsLoginDriver(lambda: ChannelsClient(tmp_path / "s.json", http=http))
    driver.start()
    assert driver.poll()["state"] == "waiting"
    out = {}
    t = threading.Thread(target=lambda: out.update(driver.poll()), daemon=True)
    t.start()
    time.sleep(0.3)
    assert t.is_alive()                                     # 状态没变：卡在 poll 里
    driver.interrupt()
    t.join(timeout=2)
    assert not t.is_alive() and out["state"] == "expired"
    asked = http.asked
    driver.close()
    time.sleep(0.2)
    assert http.asked == asked                              # 叫停之后不再问后台


class HoldDriver:
    """像视频号的登录器：poll() 等到有人推下一个状态才返回；interrupt()／close() 让卡住的 poll 马上回来（当作过期）。"""

    def __init__(self, n):
        self.n, self.closed, self.q = n, False, queue.Queue()
        self._qr = None

    def start(self):
        self._qr = b"\x89PNG-hold-" + str(self.n).encode()

    def qr_png(self):
        return self._qr

    def push(self, state):
        self.q.put(state)

    def poll(self):
        try:
            state = self.q.get(timeout=10)
        except queue.Empty:
            state = "expired"
        return {"state": "expired" if state == "__stop__" else state, "verify_kind": None, "error": ""}

    def interrupt(self):
        self.q.put("__stop__")

    def submit_verification(self, code=None, password=None):
        pass

    def result(self):
        return {"uid": f"v2_hold{self.n}@finder", "nickname": f"换码后{self.n}", "avatar": "",
                "session_state": {"finder_username": f"v2_hold{self.n}@finder"}}

    def close(self):
        self.closed = True
        self.q.put("__stop__")


class HoldFactory:
    def __init__(self):
        self.drivers = []

    def __call__(self):
        d = HoldDriver(len(self.drivers) + 1)
        self.drivers.append(d)
        return d


def wait_for(fn, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if fn():
            return True
        time.sleep(0.01)
    return False


def test_refresh_swaps_in_a_new_qr_code_and_keeps_the_login(tmp_path):
    """「换一张」：同一次扫码（login_id 不变）换一个新登录器、新二维码；旧的登录器关掉。"""
    storage, factory = Storage.sqlite(), HoldFactory()
    m = AccountManager(storage, file_cfg(), client_factory=lambda platform: DemoClient(NOON),
                       cipher=SessionCipher(tmp_path / "session.key"), worker_id="w1", clock=Clock(),
                       completer=None, login_drivers={"channels": factory})
    m.start(run_threads=False)
    try:
        lid = m.start_login("channels", owner_id=1)
        assert wait_for(lambda: m.login_status(lid)["state"] == "waiting")
        first = m.login_qr(lid)
        assert first == b"\x89PNG-hold-1"
        factory.drivers[0].push("no_account")
        assert wait_for(lambda: m.login_status(lid)["state"] == "no_account")

        m.refresh_login(lid)
        st = m.login_status(lid)
        assert st["state"] in ("starting", "waiting")          # 马上就不再显示旧状态
        assert wait_for(lambda: m.login_status(lid)["state"] == "waiting" and m.login_qr(lid) == b"\x89PNG-hold-2")
        assert len(factory.drivers) == 2 and factory.drivers[0].closed and not factory.drivers[1].closed

        factory.drivers[1].push("ok")
        assert wait_for(lambda: m.login_status(lid)["state"] == "ok")
        acct = storage.get_account(m.login_status(lid)["account_id"])
        assert acct["uid"] == "v2_hold2@finder" and acct["owner_id"] == 1
    finally:
        m.stop()


def test_refresh_is_refused_once_the_scan_is_over(tmp_path):
    storage = Storage.sqlite()
    m = make_manager(storage, tmp_path)
    m.start(run_threads=False)
    lid, st = login(m, owner_id=1)
    assert st["state"] == "ok"
    with pytest.raises(ActionError, match="这次扫码已经结束"):
        m.refresh_login(lid)
    with pytest.raises(ActionError, match="找不到这次登录"):
        m.refresh_login("no-such-login")


def test_admin_relogin_to_a_new_account_keeps_the_original_owner(tmp_path):
    storage, scanner = Storage.sqlite(), Scanner("v2_a@finder", "A号")
    m = make_manager(storage, tmp_path, scanner=scanner)
    m.start(run_threads=False)
    _, st = login(m, owner_id=5)
    a = st["account_id"]
    scanner.uid, scanner.nickname = "v2_c@finder", "C号"
    _, st = login(m, account_id=a)                                    # 管理员（owner_id=None）替人更新登录
    c = st["account_id"]
    assert st["state"] == "ok" and c != a and st["note"].startswith("你扫的是「C号」")
    assert storage.get_account(c)["owner_id"] == 5 and storage.get_account(a)["owner_id"] == 5


def test_one_scan_per_target_and_at_most_three_per_user(tmp_path):
    storage, scanner = Storage.sqlite(), Scanner("v2_a@finder", "A号", verify="sms")
    m = make_manager(storage, tmp_path, scanner=scanner)
    m.start(run_threads=False)
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1)
    b = bind(storage, m.cipher, "v2_b@finder", "B号", owner=1)
    c = bind(storage, m.cipher, "v2_c@finder", "C号", owner=1)
    first = m.start_login("channels", owner_id=1)
    assert m.login_status(first)["state"] == "verify_required"
    assert m.start_login("channels", owner_id=1) == first                     # 同一个目标：还是那一次
    assert len(scanner.drivers) == 1
    m.start_login("channels", account_id=a, owner_id=1)
    m.start_login("channels", account_id=b, owner_id=1)
    with pytest.raises(ActionError, match="同时进行的扫码太多，请先完成或关闭之前的"):
        m.start_login("channels", account_id=c, owner_id=1)
    m.start_login("channels", owner_id=2)                                     # 别人不受影响
    m.submit_login_verification(first, code="1")
    assert m.login_status(first)["state"] == "ok"
    m.start_login("channels", account_id=c, owner_id=1)                       # 完成一个就能再开


def test_unbind_cancels_scans_for_that_account_and_stale_verifications_close(tmp_path):
    storage, clock = Storage.sqlite(), Clock()
    scanner = Scanner("v2_a@finder", "A号", verify="sms")
    m = make_manager(storage, tmp_path, clock=clock, scanner=scanner)
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1)
    m.start(run_threads=False)
    lid = m.start_login("channels", account_id=a, owner_id=1)
    assert m.login_status(lid)["state"] == "verify_required"
    m.unbind(a)
    st = m.login_status(lid)
    assert st["state"] == "error" and st["error"] == "这个账号已解绑，扫码已取消"
    assert scanner.drivers[-1].closed is True
    with pytest.raises(ActionError, match="现在不需要验证"):
        m.submit_login_verification(lid, code="1")
    assert storage.get_account(a)["status"] == "unbound"

    lid = m.start_login("channels", owner_id=1)
    assert m.login_status(lid)["state"] == "verify_required"
    clock.now += 599
    m.renew_leases()
    assert m.login_status(lid)["state"] == "verify_required"
    clock.now += 2
    m.renew_leases()
    st = m.login_status(lid)
    assert st["state"] == "expired" and scanner.drivers[-1].closed is True
    with pytest.raises(ActionError, match="现在不需要验证"):
        m.submit_login_verification(lid, code="1")


def test_lost_lease_mid_tick_blocks_the_claim(tmp_path):
    storage, clock = Storage.sqlite(), Clock()
    stolen = []

    def completer(system, user):
        if not stolen:      # 拟稿期间（同步之后、发送之前）租约过期，被另一个程序接手
            clock.now += 200
            stolen.append(storage.acquire_lease(a, "w2", clock.now, 90))
        return "谢谢你的支持"

    m = make_manager(storage, tmp_path, clock=clock, completer=completer)
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1)
    m.start(run_threads=False)
    e = m.engine(a)
    e.tick(NOON)
    assert stolen == [True]
    assert e.client.sent == [] and storage.view(a).by_status("sending", "sent") == []
    assert {r["comment_id"] for r in storage.view(a).by_status("approved")} == {"1001", "1003"}
    assert m.snapshot()["accounts"][0]["account"]["managed_elsewhere"] is True

    storage.release_lease(a, "w2")                  # 另一个程序退出了；我们重新拿到租约
    clock.now += 31
    e.tick()
    assert e.last_sync_at == clock.now              # 先全量同步一次才发
    assert sent_ids(e) == ["1001"]


def stolen_mid_sync(storage, tmp_path, clock, comment_id, from_status):
    """第一轮正常同步并发出 1001；第二轮同步途中租约过期、被 w2 接手，w2 正在发 comment_id。"""
    holder = {}

    class Stealing(DemoClient):
        steal = False

        def list_posts(self, page_size=20):
            if self.steal:
                self.steal = False
                clock.now += 200
                assert storage.acquire_lease(holder["a"], "w2", clock.now, 90)
                assert storage.view(holder["a"]).transition(comment_id, (from_status,), "sending")
            return super().list_posts(page_size)

    m = AccountManager(storage, file_cfg(), client_factory=lambda platform: Stealing(NOON),
                       cipher=SessionCipher(tmp_path / "session.key"), worker_id="w1", clock=clock,
                       spawn=lambda fn: fn(), completer=None, login_drivers={"channels": Scanner()})
    a = holder["a"] = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1)
    m.start(run_threads=False)
    e = m.engine(a)
    e.tick()
    assert sent_ids(e) == ["1001"]
    e.client.steal = True
    clock.now = NOON + 300
    e.tick()
    return a, e


def test_lost_lease_mid_sync_does_not_park_the_new_holders_send(tmp_path):
    storage, clock = Storage.sqlite(), Clock()
    # 1006 在 export_B，评论数没变，这次同步不重拉它，只有「交给人」那一步会碰它
    a, e = stolen_mid_sync(storage, tmp_path, clock, "1006", "skipped")
    assert storage.view(a).get("1006")["status"] == "sending"        # 没被当成「发到一半被中断」
    assert sent_ids(e) == ["1001"]


def test_stale_sync_does_not_mark_a_sending_row_failed(tmp_path):
    storage, clock = Storage.sqlite(), Clock()
    # 1003 在 export_A（发过回复、评论数变了，这次会重拉）：后台还没有 w2 的回复，
    # 丢了租约的这一轮同步不能据此把它核对成「没发出去」
    a, e = stolen_mid_sync(storage, tmp_path, clock, "1003", "approved")
    assert storage.view(a).get("1003")["status"] == "sending"
    assert sent_ids(e) == ["1001"]


def test_regaining_the_lease_mid_tick_does_not_send_before_a_full_sync(tmp_path):
    storage, clock = Storage.sqlite(), Clock()
    step = []

    class Flaky(DemoClient):
        def list_posts(self, page_size=20):
            if step == ["steal"]:
                step[0] = "regain"
                clock.now += 200                # 同步途中租约过期、被另一个程序接手
                assert storage.acquire_lease(a, "w2", clock.now, 90)
                self._post("export_A")["commentCount"] += 1               # export_A 要重拉，但会拉失败
                self.comments["export_B"].append(self._c("1100", "新粉丝", "讲得真好呀", NOON + 400))
                self._post("export_B")["commentCount"] += 1               # export_B 来了要拟稿的新评论
            return super().list_posts(page_size)

        def list_comments(self, export_id):
            if step == ["regain"] and export_id == "export_A":
                raise ChannelsError("网络错误")
            return super().list_comments(export_id)

    def completer(system, user):
        if step == ["regain"]:                  # 拟稿很久；期间那个程序退出了，续租线程把租约拿了回来
            step[0] = "done"
            storage.release_lease(a, "w2")
            m.renew_leases()
        return "谢谢你的支持"

    m = AccountManager(storage, file_cfg("review"), client_factory=lambda platform: Flaky(NOON),
                       cipher=SessionCipher(tmp_path / "session.key"), worker_id="w1", clock=clock,
                       spawn=lambda fn: fn(), completer=completer, login_drivers={"channels": Scanner()})
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1, mode="review")
    m.start(run_threads=False)
    e = m.engine(a)
    e.tick()
    view = storage.view(a)
    assert view.transition("1001", ("drafted",), "approved", send_after=None)      # export_A 下批准了一条
    view.set_status("1006", "approved", draft="谢谢", send_after=None)             # export_B 下也有一条到期
    step.append("steal")
    clock.now = NOON + 300
    e.tick()
    assert step == ["done"] and view.get("1100")["status"] == "drafted"
    assert e.unverified == {"export_A"}         # 丢了租约也照样记下哪些作品没拉到
    assert e.client.sent == []                  # 同一轮里租约又回来了也不发：要先全量同步
    assert view.get("1001")["status"] == "approved" and view.get("1006")["status"] == "approved"
    clock.now += 31
    e.tick()
    assert e.last_sync_at == clock.now and e.unverified == set()
    assert len(e.client.sent) == 1


def test_rebind_reset_is_completed_after_a_failed_write(tmp_path):
    storage, scanner = Storage.sqlite(), Scanner("v2_x@finder", "X号")
    m = make_manager(storage, tmp_path, scanner=scanner)
    m.start(run_threads=False)
    _, st = login(m, owner_id=1)
    x = st["account_id"]
    storage.set_setting(f"account:{x}", "overrides", {"reply": {"mode": "auto", "persona": "A的人设"}})
    storage.view(x).rule_add(["定投"], ["A的专属答案"], now=NOON)
    m.unbind(x)

    def lost(aid):
        raise DatabaseError("数据库操作失败：(2013, 'Lost connection')")

    storage.reset_account_settings = lost       # upsert 之后的清除那一句断线（写入不重试）
    _, st = login(m, owner_id=2)
    assert st["state"] == "error"
    acct = storage.get_account(x)
    assert acct["owner_id"] == 2 and acct["status"] == "active"       # upsert 已经生效
    assert count_rows(storage, "rules", x) == 1                        # 清除没做成
    del storage.reset_account_settings

    # 重启：建引擎之前先把没做完的补完
    m2 = make_manager(storage, tmp_path, worker="w2", scanner=scanner)
    m2.start(run_threads=False)
    assert storage.get_setting(f"account:{x}", "overrides") == {"reply": {"mode": "review"}}
    assert count_rows(storage, "rules", x) == 0
    assert storage.get_setting("platform:channels", m2._pending_key("channels", "v2_x@finder")[1]) is None

    # 换一个人再来一次，这次断在「我确认后发」那一句；不重启，直接重新扫码也会补完
    storage.set_setting(f"account:{x}", "overrides", {"reply": {"mode": "auto", "persona": "B的人设"}})
    storage.view(x).quick_add("B的快捷回复", now=NOON)
    m2.unbind(x)
    real_set = storage.set_setting

    def flaky_set(scope, name, value):
        if name == "overrides":
            storage.set_setting = real_set
            raise DatabaseError("数据库操作失败：(2006, 'MySQL server has gone away')")
        real_set(scope, name, value)

    storage.set_setting = flaky_set
    _, st = login(m2, owner_id=3)
    assert st["state"] == "error" and storage.get_account(x)["owner_id"] == 3
    assert storage.get_setting(f"account:{x}", "overrides") is None   # 清掉了，但没写上「我确认后发」
    del storage.set_setting
    _, st = login(m2, owner_id=3)
    assert st["state"] == "ok" and st["account_id"] == x
    assert storage.get_setting(f"account:{x}", "overrides") == {"reply": {"mode": "review"}}
    assert count_rows(storage, "quick_replies", x) == 0
    assert m2.snapshot()["accounts"][0]["mode"] == "review"


def test_cancel_during_a_failed_verification_is_kept(tmp_path):
    storage = Storage.sqlite()

    class FailingVerify(TwoStepDriver):
        def submit_verification(self, code=None, password=None):
            m.unbind(a)                         # 正在填验证码的时候，号被解绑了
            raise RuntimeError("验证服务出错")

    driver = FailingVerify()
    m = make_manager(storage, tmp_path, scanner=lambda: driver)
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1)
    m.start(run_threads=False)
    lid = m.start_login("channels", account_id=a, owner_id=1)
    assert m.login_status(lid)["state"] == "verify_required"
    m.submit_login_verification(lid, code="1")
    st = m.login_status(lid)
    assert st["state"] == "error" and st["error"] == "这个账号已解绑，扫码已取消"
    assert driver.closed is True


def test_slow_lease_renewal_is_judged_by_the_time_after_it(tmp_path):
    storage, clock = Storage.sqlite(), Clock()
    m = make_manager(storage, tmp_path, clock=clock)
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1)
    m.start(run_threads=False)
    acquire = storage.acquire_lease

    def slow(aid, worker_id, now, ttl):
        clock.now += 70     # 远程数据库卡了 70 秒才回
        return acquire(aid, worker_id, now, ttl)

    storage.acquire_lease = slow
    clock.now = NOON + 31
    e = m.engine(a)
    e.tick()
    assert e.last_sync_at == 0 and e.client.sent == []   # 续上的租约只剩 20 秒，不够发一条


def test_login_loss_never_brings_back_an_unbound_account(tmp_path):
    storage = Storage.sqlite()
    m = make_manager(storage, tmp_path)
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1)
    m.start(run_threads=False)
    e = m.engine(a)
    e.client = Expired(NOON)
    storage.set_account_status(a, "unbound")        # 另一个程序刚刚解绑了它
    e.tick()
    assert e.login_required is True and storage.get_account(a)["status"] == "unbound"


def test_engine_that_fails_to_start_is_removed_and_its_lease_released(tmp_path, monkeypatch):
    storage = Storage.sqlite()
    m = make_manager(storage, tmp_path, scanner=Scanner("v2_n@finder", "新号"))
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1)

    def boom(self, run_thread=True):
        raise RuntimeError("起不来")

    monkeypatch.setattr(Engine, "start", boom)
    m.start(run_threads=False)
    with pytest.raises(ActionError, match="找不到这个账号"):
        m.engine(a)
    assert storage.get_account(a)["worker_id"] is None
    assert any("账号启动失败" in ev["message"] for ev in storage.events(account_id=a))

    _, st = login(m, owner_id=1)
    assert st["state"] == "error"
    n = storage.find_account("channels", "v2_n@finder")["id"]
    with pytest.raises(ActionError, match="找不到这个账号"):
        m.engine(n)
    assert storage.get_account(n)["worker_id"] is None


def test_merged_settings_are_cached_briefly_and_invalidated(tmp_path):
    storage, clock = Storage.sqlite(), Clock()
    m = make_manager(storage, tmp_path, clock=clock)
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1, mode="auto")
    b = bind(storage, m.cipher, "v2_b@finder", "B号", owner=1, mode="auto")
    m.start(run_threads=False)
    ea, eb = m.engine(a), m.engine(b)
    assert ea.cfg()["reply"]["mode"] == "auto"
    ea.cfg()["reply"]["mode"] = "改坏了"                               # 拿到的是复本
    assert ea.cfg()["reply"]["mode"] == "auto"
    storage.set_setting(f"account:{a}", "overrides", {"reply": {"mode": "delay"}})
    assert ea.cfg()["reply"]["mode"] == "auto"                         # 缓存期内（起 60 秒）用缓存
    clock.now += CONFIG_TTL
    assert ea.cfg()["reply"]["mode"] == "delay"                        # 过期了重新合并
    storage.set_setting(f"account:{a}", "overrides", {"reply": {"mode": "review"}})
    m.invalidate_config(a)
    assert ea.cfg()["reply"]["mode"] == "review"                       # 本程序改的：立刻生效
    assert eb.cfg()["reply"]["mode"] == "auto"
    storage.set_setting("user:1:platform:channels", "persona", "主人的新人设")
    m.invalidate_config()
    assert eb.cfg()["reply"]["persona"] == "主人的新人设"


def test_engine_options_reach_every_engine(tmp_path):
    storage = Storage.sqlite()
    cfg = file_cfg()
    m = AccountManager(storage, cfg, client_factory=lambda platform: DemoClient(NOON),
                       cipher=SessionCipher(tmp_path / "session.key"), worker_id="w1", clock=Clock(),
                       spawn=lambda fn: fn(), completer=None, login_drivers={"channels": Scanner("v2_n@finder")},
                       engine_options={"start_paused": True, "sync_interval": 20})
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1)
    m.start(run_threads=False)
    _, st = login(m, owner_id=1)
    for aid in (a, st["account_id"]):
        e = m.engine(aid)
        assert e.paused is True and e.sync_interval == 20 and e.snapshot()["engine"]["interval"] == 20
        assert storage.get_setting(f"account:{aid}", "paused") is None    # start_paused 不存库
    with pytest.raises(ValueError):
        AccountManager(storage, cfg, client_factory=lambda platform: DemoClient(NOON),
                       cipher=SessionCipher(tmp_path / "session.key"), engine_options={"can_run": None})


# ---- 总审修正 1：解绑后重新绑定、管理员转移，旧的发送队列不经确认绝不发出去 ----

def queue_backlog_then_unbind(storage, m):
    """owner 1 绑一个号、切到延迟自动发，同步后排好几条回复（10 分钟后才到期），然后解绑。"""
    _, st = login(m, owner_id=1)
    x = st["account_id"]
    storage.set_setting(f"account:{x}", "overrides", {"reply": {"mode": "delay"}})
    m.invalidate_config(x)
    m.engine(x).tick()
    queued = [r["comment_id"] for r in storage.view(x).by_status("approved")]
    assert queued                                                     # 排好了、还没到期
    m.unbind(x)
    return x, queued


@pytest.mark.parametrize("new_owner", [1, 2], ids=["same-owner", "new-owner"])
def test_rebinding_after_unbind_never_sends_the_old_queue_without_review(tmp_path, new_owner):
    storage, clock = Storage.sqlite(), Clock()
    m = make_manager(storage, tmp_path, clock=clock, scanner=Scanner("v2_x@finder", "X号"), mode="delay")
    m.start(run_threads=False)
    x, queued = queue_backlog_then_unbind(storage, m)
    view = storage.view(x)
    assert view.by_status("approved") == []                          # 解绑时排好的回复撤回等确认
    assert {view.get(c)["status"] for c in queued} == {"drafted"}

    clock.now += 3 * 86400                                           # 几天后重新扫码绑定
    _, st = login(m, owner_id=new_owner)
    assert st["state"] == "ok" and st["account_id"] == x
    assert storage.get_account(x)["owner_id"] == new_owner
    e = m.engine(x)
    assert e.cfg()["reply"]["mode"] == "review"
    for _ in range(10):
        clock.now += 120
        e.tick()
    assert e.client.sent == [] and view.by_status("approved") == []
    assert {view.get(c)["status"] for c in queued} == {"drafted"}

    # 有人确认之后才发
    assert service.approve_all(view, clock.now) >= len(queued)
    for _ in range(len(queued) * 3):
        clock.now += 60
        e.tick()
    assert set(queued) <= set(sent_ids(e))


def test_rebind_of_an_unbound_account_with_a_legacy_queue_holds_it(tmp_path):
    """修正以前解绑的号，库里可能还留着「待发送」：重新绑定时一样撤回等确认。"""
    storage, clock = Storage.sqlite(), Clock()
    m = make_manager(storage, tmp_path, clock=clock, scanner=Scanner("v2_x@finder", "X号"), mode="delay")
    m.start(run_threads=False)
    x, queued = queue_backlog_then_unbind(storage, m)
    view = storage.view(x)
    for cid in queued:                                               # 模拟旧版解绑：队列原样留着
        view.set_status(cid, "approved", send_after=NOON)
    clock.now += 86400
    _, st = login(m, owner_id=2)
    assert st["state"] == "ok"
    assert view.by_status("approved") == [] and {view.get(c)["status"] for c in queued} == {"drafted"}
    e = m.engine(x)
    for _ in range(5):
        clock.now += 120
        e.tick()
    assert e.client.sent == []


def test_admin_transfer_switches_to_review_and_holds_the_queue(tmp_path):
    storage, clock = Storage.sqlite(), Clock()
    m = make_manager(storage, tmp_path, clock=clock, mode="delay")
    owner = storage.create_user("alice", "{}", "", "member", NOON)
    to = storage.create_user("bob", "{}", "", "member", NOON)
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=owner, mode="delay")
    m.start(run_threads=False)
    e = m.engine(a)
    e.tick()
    view = storage.view(a)
    queued = [r["comment_id"] for r in view.by_status("approved")]
    assert queued
    assert m.transfer(a, owner) == 0 and view.by_status("approved") != []      # 擁有者没变：什么都不做
    assert storage.get_setting(f"account:{a}", "overrides") == {"reply": {"mode": "delay"}}

    held = m.transfer(a, to)
    assert held == len(queued)
    assert storage.get_account(a)["owner_id"] == to
    assert e.cfg()["reply"]["mode"] == "review"
    assert storage.get_setting(f"account:{a}", "overrides") == {"reply": {"mode": "review"}}    # 先清再设
    assert view.by_status("approved") == [] and {view.get(c)["status"] for c in queued} == {"drafted"}
    for _ in range(10):
        clock.now += 120
        e.tick()
    assert e.client.sent == []
    with pytest.raises(ActionError, match="找不到这个账号"):
        m.transfer(999, to)


def test_claiming_an_ownerless_account_goes_to_review_and_holds_its_queue(tmp_path):
    """没有擁有者的旧号被成员扫码认领，也是换了擁有者：先「我确认后发」，之前排好的回复撤回等确认。"""
    storage, clock = Storage.sqlite(), Clock()
    m = make_manager(storage, tmp_path, clock=clock, scanner=Scanner("v2_old@finder", "旧号"), mode="delay")
    old = bind(storage, m.cipher, "v2_old@finder", "旧号", owner=None, mode="delay")
    m.start(run_threads=False)
    m.engine(old).tick()
    view = storage.view(old)
    queued = [r["comment_id"] for r in view.by_status("approved")]
    assert queued

    _, st = login(m, owner_id=1)
    assert st["state"] == "ok" and st["account_id"] == old and storage.get_account(old)["owner_id"] == 1
    e = m.engine(old)
    assert e.cfg()["reply"]["mode"] == "review"
    assert view.by_status("approved") == [] and {view.get(c)["status"] for c in queued} == {"drafted"}
    for _ in range(10):
        clock.now += 120
        e.tick()
    assert e.client.sent == []


# ---- 平台刷新过的登录凭证存回库（重启时用最新的，不退回扫码那时的）----

class Refreshing(DemoClient):
    """会导出登录状态的假客户端：sid 模拟平台在访问时刷新的 cookie。"""

    def __init__(self, now):
        super().__init__(now)
        self.sid = "scan"

    def import_session(self, state):
        self.sid = (state.get("cookies") or {}).get("sid", self.sid)

    def export_session(self):
        return {"cookies": {"sid": self.sid}, "finder_username": "v2_a@finder", "nickname": "A号"}


def refreshing_manager(storage, tmp_path, clock, client_cls=Refreshing):
    return AccountManager(storage, file_cfg(), client_factory=lambda platform: client_cls(NOON),
                          cipher=SessionCipher(tmp_path / "session.key"), worker_id="w1", clock=clock,
                          spawn=lambda fn: fn(), completer=None)


def test_refreshed_cookies_are_saved_back_after_a_good_sync(tmp_path):
    storage, clock = Storage.sqlite(), Clock()
    m = refreshing_manager(storage, tmp_path, clock)
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1)
    m.start(run_threads=False)
    e = m.engine(a)
    e.client.sid = "fresh"
    clock.now = NOON + 3600
    e.tick()
    assert storage.load_session(a, m.cipher)["cookies"] == {"sid": "fresh"}
    assert storage.get_account(a)["session_saved_at"] == NOON            # 「上次扫码」不变


def test_session_is_written_only_when_it_changed_and_compared_at_most_every_ten_minutes(tmp_path, monkeypatch):
    from sph_reply import engine as engine_mod
    storage, clock = Storage.sqlite(), Clock()
    m = refreshing_manager(storage, tmp_path, clock)
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1)
    m.start(run_threads=False)
    writes = []
    real = storage.update_session
    monkeypatch.setattr(storage, "update_session", lambda aid, state, cipher: writes.append(state) or real(aid, state, cipher))
    e = m.engine(a)
    e.tick()
    assert len(writes) == 1                                              # 第一次成功访问后对一次
    e.client.sid = "fresh"
    clock.now += 300
    e.next_sync_at = 0
    e.tick()
    assert len(writes) == 1                                              # 十分钟内不再比
    clock.now += engine_mod.SESSION_SAVE_EVERY
    e.next_sync_at = 0
    e.tick()
    assert [w["cookies"]["sid"] for w in writes] == ["scan", "fresh"]
    clock.now += engine_mod.SESSION_SAVE_EVERY
    e.next_sync_at = 0
    e.tick()
    assert len(writes) == 2                                              # 没变不写


def test_a_newly_scanned_client_is_compared_on_its_first_good_sync_not_ten_minutes_later(tmp_path, monkeypatch):
    storage, clock = Storage.sqlite(), Clock()
    m = refreshing_manager(storage, tmp_path, clock)
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1)
    m.start(run_threads=False)
    writes = []
    real = storage.update_session
    monkeypatch.setattr(storage, "update_session", lambda aid, state, cipher: writes.append(state) or real(aid, state, cipher))
    e = m.engine(a)
    e.tick()
    assert len(writes) == 1
    fresh = Refreshing(NOON)
    fresh.sid = "rescanned"
    e.use_client(fresh)
    clock.now += 60
    e.next_sync_at = 0
    e.tick()
    assert [w["cookies"]["sid"] for w in writes] == ["scan", "rescanned"]


def test_session_is_not_saved_when_the_login_is_lost(tmp_path):
    class Lost(Refreshing):
        def list_posts(self, page_size=20):
            raise AuthExpired("登录已失效，请重新扫码", code=300334)

    storage, clock = Storage.sqlite(), Clock()
    m = refreshing_manager(storage, tmp_path, clock, Lost)
    a = bind(storage, m.cipher, "v2_a@finder", "A号", owner=1)
    m.start(run_threads=False)
    e = m.engine(a)
    e.client.sid = "dead"
    e.tick()
    assert storage.load_session(a, m.cipher) == {"finder_username": "v2_a@finder", "nickname": "A号"}


def test_accounts_builds_xiaohongshu_client_with_pool():
    """工厂不认小红书、但有浏览器池：_client 用 XiaohongshuClient，并已经 import_session；没有池就照原样拒绝。"""
    from sph_reply.platforms.xiaohongshu import XiaohongshuClient

    def refuse(platform):
        raise ActionError("这个平台即将支持")

    m = AccountManager.__new__(AccountManager)          # 只测 _client：不需要数据库
    pool = object()
    m.client_factory, m.pool = refuse, pool
    state = {"cookies": [{"name": "web_session", "value": "s3cret", "domain": ".xiaohongshu.com", "path": "/"}],
             "profile": "acct-xiaohongshu-test", "uid": "owner", "nickname": "我的号"}
    client = m._client("xiaohongshu", dict(state))
    assert isinstance(client, XiaohongshuClient) and client.pool is pool
    assert client.finder_username == "owner" and client.nickname == "我的号"
    with pytest.raises(ActionError):
        m._client("taobao", {})                         # 还没开放的平台照旧拒绝
    m.pool = None
    with pytest.raises(ActionError):
        m._client("xiaohongshu", dict(state))


def test_accounts_builds_kuaishou_client_with_pool():
    """工厂不认快手、但有浏览器池：_client 用 KuaishouClient，并已经 import_session；没有池就照原样拒绝。"""
    from sph_reply.platforms.kuaishou import KuaishouClient

    def refuse(platform):
        raise ActionError("这个平台即将支持")

    m = AccountManager.__new__(AccountManager)
    pool = object()
    m.client_factory, m.pool = refuse, pool
    state = {"cookies": [{"name": "kuaishou.web.cp.api_st", "value": "s3cret", "domain": ".kuaishou.com", "path": "/"}],
             "profile": "acct-kuaishou-test", "uid": "9999999999", "nickname": "我的号"}
    client = m._client("kuaishou", dict(state))
    assert isinstance(client, KuaishouClient) and client.pool is pool
    assert client.finder_username == "9999999999" and client.nickname == "我的号"
    m.pool = None
    with pytest.raises(ActionError):
        m._client("kuaishou", dict(state))
