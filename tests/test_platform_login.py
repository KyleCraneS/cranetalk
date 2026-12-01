"""抖音／快手／小红书：能力表、[platforms] enabled、浏览器扫码登录器（BrowserLoginDriver）、采样去敏。

登录器全部用假的浏览器池和假 Page（不开浏览器、不联网）：假 Page 按剧本回答状态脚本、二维码位置、正向证据。
SPH_TEST_BROWSER=1 时另跑真 Chromium 109：三个平台各打开一次登录页拿到二维码 PNG、未登录时正向证据是 None
（要联网，不扫码，PNG 写在 tmp_path）；以及在本机空白页上把平台接口换成固定回答，跑三个平台真正的正向证据脚本（不联网）。
"""
from __future__ import annotations

import hashlib
import http.server
import json
import logging
import os
import shutil
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest

from sph_reply import accounts as accounts_mod
from sph_reply import config as C
from sph_reply import service
from sph_reply.accounts import AccountManager
from sph_reply.browser.cdp import BrowserError, CdpError
from sph_reply.crypto import SessionCipher
from sph_reply.demo import DemoClient
from sph_reply.platforms import login as login_mod
from sph_reply.platforms.caps import PLATFORM_CAPS
from sph_reply.platforms.login import LOGIN_SPECS, BrowserLoginDriver
from sph_reply.platforms.probe import sanitize
from sph_reply.service import ActionError
from sph_reply.store import Storage

SPH_TEST_BROWSER = os.environ.get("SPH_TEST_BROWSER") == "1"
ROOT = Path(__file__).resolve().parent.parent

PNG = b"\x89PNG\r\n\x1a\n"


# ---------------------------------------------------------------- 假的浏览器池和页面

class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakePage:
    """按剧本回答：statuses 是状态脚本依次返回的值（用完后一直返回最后一个）；whoami 依次返回的正向证据。"""

    def __init__(self, statuses=("waiting",), whoami=(None,), qr=True, clock=None):
        self.statuses = list(statuses)
        self.whoami_results = list(whoami)
        self.qr = qr
        self.clock = clock
        self.calls: list[str] = []          # 执行过的脚本（假规格里的名字）
        self.gotos: list[str] = []
        self.shots = 0
        self.cookie_reads = 0
        self.qr_key = "k1"
        self.location = "about:blank"
        self.request_code = "sent"          # REQUEST_CODE 的回答，和真脚本一致：sent／option／none

    # Page 的接口
    def goto(self, url, wait_seconds=6):
        self.gotos.append(url)
        self.location = url

    def evaluate(self, expr, await_promise=False):
        self.calls.append(expr)
        if expr == "FIND_QR":
            return {"x": 10, "y": 20, "w": 180, "h": 180, "key": self.qr_key} if self.qr else None
        if expr == "STATUS":
            st = self.statuses[0] if len(self.statuses) == 1 else self.statuses.pop(0)
            if isinstance(st, Exception):
                raise st
            return st
        if expr == "REFRESH":
            self.qr_key = "k2"              # 平台换了一张二维码
            return True
        if expr == "REQUEST_CODE":
            return self.request_code
        if expr == "SWITCH":
            return True
        if expr.startswith("VERIFY "):
            return True
        return None

    def screenshot(self, clip=None):
        self.shots += 1
        return PNG + f"{self.qr_key}-{self.shots}".encode()

    def cookies(self):
        self.cookie_reads += 1
        return [{"name": "sessionid", "value": "secret-cookie", "domain": ".douyin.com", "path": "/"}]

    def url(self):
        return self.location

    # 假规格里的正向证据
    def whoami(self):
        r = self.whoami_results[0] if len(self.whoami_results) == 1 else self.whoami_results.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class FakePool:
    def __init__(self, page, profile_root):
        self.fake_page = page
        self.profile_root = Path(profile_root)
        self.opened: list[tuple[str, Path, object]] = []
        self.closed: list[str] = []

    @contextmanager
    def page(self, key, profile, cookies=None):
        profile = Path(profile)
        assert profile.parent == self.profile_root, "资料夹必须是 profile_root 的直接子目录"
        profile.mkdir(parents=True, exist_ok=True)            # 真池启动浏览器时会建资料夹
        (profile / "Cookies").write_bytes(b"chrome cookie db")
        self.opened.append((key, profile, cookies))
        yield self.fake_page

    def close(self, key):
        self.closed.append(key)


def fake_spec(**over):
    spec = {
        "url": "https://login.example/",
        "switch_js": "SWITCH",
        "find_qr_js": "FIND_QR",
        "status_js": "STATUS",
        "refresh_js": "REFRESH",
        "request_code_js": "REQUEST_CODE",
        "verify_js": lambda kind, value: "VERIFY " + json.dumps({"kind": kind, "value": value}),
        "whoami": lambda page: page.whoami(),
        "home_url": "https://home.example/",
        "home_re": r"^https://home\.example/",
    }
    spec.update(over)
    return spec


def make_driver(tmp_path, page, platform="douyin", clock=None, **spec_over):
    clock = clock or FakeClock()
    page.clock = clock
    root = tmp_path / "browser"
    root.mkdir(parents=True, exist_ok=True)
    pool = FakePool(page, root)
    driver = BrowserLoginDriver(platform, pool, root, spec=fake_spec(**spec_over), clock=clock, sleep=clock.sleep)
    return driver, pool


EVIDENCE = {"uid": "100000000000001", "nickname": "晓哈哈", "avatar": "https://p3.douyinpic.com/a.jpg"}


# ---------------------------------------------------------------- 能力表、开放平台

def test_caps_cover_all_platforms():
    """每个要做的平台（淘宝不做）都有一行，栏位齐全、类型对；新平台用保守的发送节奏。"""
    assert set(PLATFORM_CAPS) == set(C.PLATFORMS) - {"taobao"}
    for platform, caps in PLATFORM_CAPS.items():
        assert caps["login"] in ("qr_http", "qr_browser"), platform
        assert isinstance(caps["verify"], list) and set(caps["verify"]) <= {"sms"}
        assert isinstance(caps["reply_max_len"], int) and caps["reply_max_len"] > 0
        assert isinstance(caps["threaded_replies"], bool)
        assert isinstance(caps["default_interval_seconds"], int) and caps["default_interval_seconds"] >= 10
        assert isinstance(caps["send_per_hour"], int) and caps["send_per_hour"] > 0
        lo, hi = caps["send_gap_seconds"]
        assert 0 < lo <= hi
    assert PLATFORM_CAPS["channels"]["login"] == "qr_http"


def test_default_sync_interval_is_15_seconds():
    """新评论要接近实时出现（改成每分钟， 再改成 15 秒）：视频号能力表和全局默认一致。
    管理员仍可在设置里调到 10–7200 秒。"""
    from sph_reply.config import DEFAULTS
    assert DEFAULTS["run"]["interval_seconds"] == 15
    assert PLATFORM_CAPS["channels"]["default_interval_seconds"] == DEFAULTS["run"]["interval_seconds"]
    assert PLATFORM_CAPS["channels"]["reply_max_len"] == service.MAX_REPLY_CHARS     # 视频号沿用现值
    assert PLATFORM_CAPS["douyin"]["verify"] == ["sms"]          # 平台不收密码
    assert [PLATFORM_CAPS[p]["reply_max_len"] for p in ("douyin", "kuaishou", "xiaohongshu")] == [100, 254, 280]
    for p in ("douyin", "kuaishou", "xiaohongshu"):
        assert PLATFORM_CAPS[p]["login"] == "qr_browser"
        assert PLATFORM_CAPS[p]["send_per_hour"] == 20 and tuple(PLATFORM_CAPS[p]["send_gap_seconds"]) == (20, 60)
        assert p in LOGIN_SPECS             # 浏览器扫码的平台都有登录规格
    assert set(LOGIN_SPECS) == {"douyin", "kuaishou", "xiaohongshu", "bilibili", "heybox"}


def test_enabled_platforms_from_config(tmp_path, caplog):
    # 没写 [platforms]：只开放视频号
    assert C.load_config()["platforms"]["enabled"] == ["channels"]
    assert C.enabled_platforms(C.load_config()) == ("channels",)
    assert C.ENABLED_PLATFORMS == ("channels",)

    # 写了：按 config.PLATFORMS 的顺序、去重；有客户端的才开放
    path = tmp_path / "config.toml"
    path.write_text('[platforms]\nenabled = ["douyin", "channels", "douyin"]\n', encoding="utf-8")
    cfg = C.load_config(path)
    assert C.enabled_platforms(cfg, ready={"channels", "douyin"}) == ("channels", "douyin")

    # 还没有客户端的平台：忽略并记日志（服务照常启动）
    with caplog.at_level(logging.WARNING, logger="sph_reply.platforms"):
        assert C.enabled_platforms(cfg, ready={"channels"}) == ("channels",)
    assert "douyin" in caplog.text and "客户端" in caplog.text

    # 开放列表里没有视频号：照配置办，但记一条警告（现有视频号会全部停掉）
    caplog.clear()
    path.write_text('[platforms]\nenabled = ["douyin"]\n', encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="sph_reply.platforms"):
        assert C.enabled_platforms(C.load_config(path), ready={"channels", "douyin"}) == ("douyin",)
    assert "视频号" in caplog.text and "不会启动" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="sph_reply.platforms"):
        C.enabled_platforms(C.load_config())
    assert "视频号" not in caplog.text

    # 写错的平台代码、格式不对：启动时就报清楚的错
    path.write_text('[platforms]\nenabled = ["channels", "tiktok"]\n', encoding="utf-8")
    with pytest.raises(ValueError, match="tiktok"):
        C.load_config(path)
    path.write_text('[platforms]\nenabled = "channels"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="platforms"):
        C.load_config(path)


# ---------------------------------------------------------------- AccountManager：按开放平台注册登录器、持有浏览器池

class PoolStub:
    def __init__(self, root):
        self.profile_root = Path(root)
        self.starts = 0
        self.stops = 0

    def start(self):
        self.starts += 1

    def stop(self):
        self.stops += 1


def _manager(tmp_path, cfg, pool):
    return AccountManager(Storage.sqlite(), cfg, client_factory=lambda platform: DemoClient(),
                          cipher=SessionCipher(tmp_path / "s.key"), spawn=lambda fn: fn(), completer=None, pool=pool)


def test_manager_registers_browser_login_for_enabled_platforms(tmp_path, monkeypatch):
    cfg = C.load_config()
    cfg["platforms"]["enabled"] = ["channels", "douyin", "xiaohongshu"]
    monkeypatch.setattr(accounts_mod, "CLIENT_PLATFORMS", frozenset({"channels", "douyin"}))
    pool = PoolStub(tmp_path / "browser")
    m = _manager(tmp_path, cfg, pool)
    assert m.enabled_platforms == ("channels", "douyin")          # 小红书还没有客户端：不开放
    assert set(m.login_drivers) == {"channels", "douyin"}
    driver = m.login_drivers["douyin"]()
    assert isinstance(driver, BrowserLoginDriver) and driver.platform == "douyin"
    assert driver.profile.parent == pool.profile_root and driver.profile.name.startswith("login-")
    with pytest.raises(ActionError, match="即将支持"):
        m.start_login("xiaohongshu")

    (pool.profile_root / "login-0123abcd").mkdir(parents=True)     # 上次没收尾的扫码临时资料夹
    (pool.profile_root / "old-acct-douyin-0123456789abcdef-1a2b3c4d").mkdir()   # 上次改名做到一半留下的
    (pool.profile_root / "acct-douyin-0123456789abcdef").mkdir()
    m.start(run_threads=False)
    assert pool.starts == 1                 # 开了要浏览器的平台：启动时起一次浏览器池
    assert [p.name for p in pool.profile_root.iterdir()] == ["acct-douyin-0123456789abcdef"]
    m.stop()
    assert pool.stops == 1


def test_manager_without_browser_platforms_does_not_start_pool(tmp_path):
    pool = PoolStub(tmp_path / "browser")
    m = _manager(tmp_path, C.load_config(), pool)
    assert m.enabled_platforms == ("channels",) and set(m.login_drivers) == {"channels"}
    m.start(run_threads=False)
    m.stop()
    assert pool.starts == 0 and pool.stops == 1          # stop 一定关（没起过时是空操作）


@pytest.mark.parametrize("error", [BrowserError("找不到 Chrome 或 Edge"), PermissionError(13, "资料夹没有写入权限")])
def test_browser_pool_failure_does_not_take_the_service_down(tmp_path, monkeypatch, caplog, error):
    """B-I1：浏览器池起不来（BrowserError、OSError）：记错误日志和系统事件，要浏览器的平台从 enabled_platforms、
    login_drivers 拿掉（界面显示「即将支持」、扫码被拒绝、这些平台的号不建引擎），视频号照常启动。"""
    monkeypatch.setattr(accounts_mod, "CLIENT_PLATFORMS", frozenset({"channels", "douyin"}))
    cfg = C.load_config()
    cfg["platforms"]["enabled"] = ["channels", "douyin"]

    class Broken(PoolStub):
        def start(self):
            self.starts += 1
            raise error

    pool = Broken(tmp_path / "browser")
    m = _manager(tmp_path, cfg, pool)
    storage = m.storage
    ch, _ = storage.upsert_account("channels", "v2_ch@finder", "视频号A", "", 1000, owner_id=None)
    storage.save_session(ch, {"demo": True}, m.cipher, 1000)
    dy, _ = storage.upsert_account("douyin", "dy-uid-1", "抖音A", "", 1000, owner_id=None)
    assert set(m.login_drivers) == {"channels", "douyin"}
    with caplog.at_level(logging.ERROR, logger="sph_reply.accounts"):
        m.start(run_threads=False)                          # 不拋错
    assert pool.starts == 1 and pool.stops == 1             # 起到一半的收掉
    assert m.enabled_platforms == ("channels",) and set(m.login_drivers) == {"channels"}
    assert m.engine(ch) is not None                         # 视频号照常
    with pytest.raises(ActionError):
        m.engine(dy)                                        # 抖音的号不建引擎
    with pytest.raises(ActionError, match="即将支持"):
        m.start_login("douyin")
    assert "浏览器池起不来" in caplog.text and "抖音" in caplog.text
    assert any("浏览器起不来" in e["message"] and e["level"] == "error" for e in storage.events(10))
    m.stop()


def test_pool_is_built_only_when_an_open_platform_needs_it(tmp_path, monkeypatch):
    """B-M5：开放的平台里没有要浏览器的就不建 BrowserPool，也不读 [browser]（只开视频号时 [browser] 写错不影响启动）；
    要建时 [browser] 写错给清楚的错误。"""
    from sph_reply import cli
    from sph_reply.browser.pool import BrowserPool
    cfg = C.load_config()
    cfg["browser"]["max_live"] = "二十"                      # 写错了
    assert cli.browser_needed(cfg) is False and cli.make_pool(cfg, tmp_path) is None   # 只开视频号：不建、不报错
    cfg["platforms"]["enabled"] = ["channels", "taobao"]
    assert cli.browser_needed(cfg) is False                 # 淘宝还没有客户端：照样不开放、不建
    cfg["platforms"]["enabled"] = ["channels", "douyin"]
    assert cli.browser_needed(cfg) is True                  # 抖音已开放
    with pytest.raises(cli.SetupError, match=r"\[browser\] max_live 要填正整数，现在是 '二十'"):
        cli.make_pool(cfg, tmp_path)
    cfg["browser"]["max_live"] = 3
    pool = cli.make_pool(cfg, tmp_path)
    assert isinstance(pool, BrowserPool) and pool.max_live == 3 and not (tmp_path / "data" / "browser").exists()


@pytest.mark.parametrize("key,value,want", [
    ("max_live", "20", "正整数"), ("max_live", 0, "正整数"), ("max_starting", True, "正整数"),
    ("max_starting", 1.5, "正整数"), ("idle_seconds", "900", "大于 0 的秒数"), ("call_timeout", 0, "大于 0 的秒数"),
    ("call_timeout", -1.0, "大于 0 的秒数"), ("chrome_path", 123, "文字"), ("profile_root", ["data"], "文字"),
    ("profile_root", "  ", "不能是空的")])
def test_browser_settings_are_type_checked(key, value, want):
    cfg = C.load_config()
    cfg["browser"][key] = value
    with pytest.raises(ValueError, match=rf"\[browser\] {key} 要填.*{want}"):
        C.browser_settings(cfg)
    from sph_reply.browser.pool import BrowserPool
    with pytest.raises(ValueError, match=rf"\[browser\] {key}"):
        BrowserPool(cfg, Path("."))
    ok = C.browser_settings({"browser": {"idle_seconds": 0.5, "call_timeout": 2, "unknown": "忽略"}})
    assert ok["idle_seconds"] == 0.5 and ok["call_timeout"] == 2 and "unknown" not in ok and ok["max_live"] == 20


def _douyin_manager(tmp_path, monkeypatch, page):
    """开放抖音（假装有客户端）的 AccountManager，登录器是接假池的 BrowserLoginDriver。"""
    monkeypatch.setattr(accounts_mod, "CLIENT_PLATFORMS", frozenset({"channels", "douyin"}))
    cfg = C.load_config()
    cfg["platforms"]["enabled"] = ["channels", "douyin"]
    root = tmp_path / "browser"
    root.mkdir(exist_ok=True)
    clock = FakeClock()
    page.clock = clock
    pool = FakePool(page, root)
    drivers = []

    def factory():
        d = BrowserLoginDriver("douyin", pool, root, spec=fake_spec(), clock=clock, sleep=clock.sleep)
        drivers.append(d)
        return d

    storage = Storage.sqlite()
    m = AccountManager(storage, cfg, client_factory=lambda platform: DemoClient(),
                       cipher=SessionCipher(tmp_path / "s.key"), spawn=lambda fn: fn(), completer=None,
                       login_drivers={"douyin": factory})
    m._sleep = lambda s: None
    return m, storage, root, drivers


def test_profile_of_account_owned_by_someone_else_is_not_replaced(tmp_path, monkeypatch):
    """号已经绑在别人名下：这次扫码失败（OWNED），那个号的 acct-* 资料夹原封不动，这次的临时资料夹删掉。"""
    page = FakePage(statuses=["left_login_page"], whoami=[EVIDENCE])
    m, storage, root, drivers = _douyin_manager(tmp_path, monkeypatch, page)
    storage.upsert_account("douyin", EVIDENCE["uid"], "原来的号", "", 1000, owner_id=1)
    name = login_mod.profile_name("douyin", EVIDENCE["uid"])
    (root / name).mkdir()
    (root / name / "theirs.txt").write_text("别人的资料夹", encoding="utf-8")

    lid = m.start_login("douyin", owner_id=2)
    st = m.login_status(lid)
    assert st["state"] == "error" and "其他用户" in st["error"]
    assert (root / name / "theirs.txt").exists()                     # 没被这次登录换掉
    assert not drivers[0].profile.exists()                          # 这次的临时资料夹已删
    assert sorted(p.name for p in root.iterdir()) == [name]


def test_profile_adopted_only_after_binding_succeeds(tmp_path, monkeypatch):
    page = FakePage(statuses=["left_login_page"], whoami=[EVIDENCE])
    m, storage, root, drivers = _douyin_manager(tmp_path, monkeypatch, page)
    lid = m.start_login("douyin", owner_id=1)
    st = m.login_status(lid)
    assert st["state"] == "ok", st
    name = login_mod.profile_name("douyin", EVIDENCE["uid"])
    assert (root / name / "Cookies").exists() and not drivers[0].profile.exists()
    acct = storage.find_account("douyin", EVIDENCE["uid"])
    assert storage.load_session(int(acct["id"]), m.cipher)["profile"] == name


def test_verify_timeout_when_browser_reclaimed_ends_login(tmp_path, monkeypatch):
    """停在二次验证时浏览器被池收掉（重开成空白页）：提交验证码后这次登录结束，提示「验证超时，请重新扫码」。"""
    page = FakePage(statuses=["verify:sms", "gone"])
    m, storage, root, drivers = _douyin_manager(tmp_path, monkeypatch, page)
    lid = m.start_login("douyin", owner_id=1)
    assert m.login_status(lid)["state"] == "verify_required"
    m.submit_login_verification(lid, code="135790")
    st = m.login_status(lid)
    assert st["state"] == "error" and st["error"] == "验证超时，请重新扫码"
    assert not any(c.startswith("VERIFY ") for c in page.calls)     # 验证码没往空白页上填
    assert storage.find_account("douyin", EVIDENCE["uid"]) is None


# ---------------------------------------------------------------- 登录器

def test_qr_png_after_start(tmp_path):
    page = FakePage(qr=True)
    driver, pool = make_driver(tmp_path, page)
    assert driver.qr_png() is None
    driver.start()
    png = driver.qr_png()
    assert png and png.startswith(PNG)
    assert page.gotos == ["https://login.example/"]
    key, profile, cookies = pool.opened[0]
    assert key.startswith("login-") and profile.name == key and cookies is None


def test_start_without_qr_fails_clearly(tmp_path):
    page = FakePage(qr=False)
    driver, _ = make_driver(tmp_path, page)
    with pytest.raises(Exception, match="二维码"):
        driver.start()
    assert "SWITCH" in page.calls           # 找不到时试过切到扫码登录


def test_scanned_then_success_with_evidence(tmp_path):
    page = FakePage(statuses=["waiting", "scanned", "left_login_page"], whoami=[EVIDENCE])
    driver, pool = make_driver(tmp_path, page)
    driver.start()
    assert driver.poll()["state"] == "waiting"
    assert driver.poll()["state"] == "scanned"
    st = driver.poll()
    assert st == {"state": "ok", "verify_kind": None, "error": ""}
    r = driver.result()
    assert (r["uid"], r["nickname"], r["avatar"]) == (EVIDENCE["uid"], "晓哈哈", EVIDENCE["avatar"])
    state = r["session_state"]
    assert state["cookies"] == [{"name": "sessionid", "value": "secret-cookie", "domain": ".douyin.com", "path": "/"}]
    assert state["profile"].startswith("acct-douyin-")
    assert driver.poll()["state"] == "ok"           # 结束后再问还是 ok，不再碰浏览器
    assert pool.closed                              # 成功后关掉登录用的浏览器（资料夹才能改名）


def test_login_without_positive_evidence_is_not_success(tmp_path):
    """离开登录页（例如快手 sts 交接没完成）但 20 秒内拿不到自己的 uid：失败，不导出、不存 cookie。"""
    clock = FakeClock()
    page = FakePage(statuses=["left_login_page"], whoami=[None, {"uid": ""}, {"uid": "0"}, CdpError("x", "页面跳转中"), None])
    driver, pool = make_driver(tmp_path, page, clock=clock)
    driver.start()
    states = []
    for _ in range(30):
        st = driver.poll()
        states.append(st["state"])
        if st["state"] not in ("waiting", "scanned"):
            break
        clock.now += 1
    assert states[-1] == "error"
    assert st["error"] == "登录没有生效，请重新扫码"
    assert 15 <= clock.now - 1000 <= 30             # 大约等了 20 秒
    assert set(states[:-1]) <= {"scanned"}           # 等证据的时候显示「已扫码」
    assert page.cookie_reads == 0                    # 一次都没有导出 cookie
    with pytest.raises(Exception):
        driver.result()
    assert page.gotos[-1] == "https://home.example/"  # 中途自己去业务首页试过一次
    driver.close()
    assert not any(p.name.startswith(("login-", "acct-")) for p in pool.profile_root.iterdir())   # 临时资料夹删掉


def test_expired_qr_refreshes_once(tmp_path):
    page = FakePage(statuses=["waiting", "expired", "waiting", "expired"])
    driver, _ = make_driver(tmp_path, page)
    driver.start()
    first = driver.qr_png()
    assert driver.poll()["state"] == "waiting"
    assert driver.poll()["state"] == "waiting"      # 第一次过期：自己刷新，换上新二维码
    assert "REFRESH" in page.calls
    assert driver.qr_png() != first
    assert driver.poll()["state"] == "waiting"
    st = driver.poll()                               # 第二次过期：结束
    assert st["state"] == "expired" and "过期" in st["error"]
    assert page.calls.count("REFRESH") == 1


def test_waiting_recaptures_qr_when_page_changes_it(tmp_path):
    page = FakePage(statuses=["waiting"])
    driver, _ = make_driver(tmp_path, page)
    driver.start()
    first = driver.qr_png()
    driver.poll()
    assert driver.qr_png() == first                  # 二维码没变：不重截
    page.qr_key = "k9"
    driver.poll()
    assert driver.qr_png() != first


def test_verify_sms_relays_code(tmp_path):
    page = FakePage(statuses=["scanned", "verify:sms", "verify:sms", "left_login_page"], whoami=[EVIDENCE])
    driver, _ = make_driver(tmp_path, page)
    driver.start()
    assert driver.poll()["state"] == "scanned"
    st = driver.poll()
    assert st == {"state": "verify_required", "verify_kind": "sms", "error": ""}
    assert page.calls.count("REQUEST_CODE") == 1      # 进入短信验证时替使用者点一次「获取验证码」
    driver.submit_verification(code="246810")
    sent = [c for c in page.calls if c.startswith("VERIFY ")]
    assert sent == ["VERIFY " + json.dumps({"kind": "sms", "value": "246810"})]
    assert "246810" not in repr(vars(driver))         # 验证码不留在登录器里
    assert driver.poll()["state"] == "ok"
    assert driver.result()["uid"] == EVIDENCE["uid"]


def test_after_the_code_is_accepted_a_lingering_login_page_is_verifying_not_a_new_qr(tmp_path):
    """验证码通过、验证框消失后，抖音的登录页还会停一会（二维码换了、显示过期）才跳走：这时报「正在验证」，
    不截新码、不点刷新，弹窗不退回「扫码」那一步（跳回第一步，过一会又登录上了）。"""
    page = FakePage(statuses=["verify:sms", "verify:sms", "waiting", "waiting", "expired", "left_login_page"],
                    whoami=[None, EVIDENCE])
    driver, _ = make_driver(tmp_path, page)
    driver.start()
    first = driver.qr_png()
    assert driver.poll()["state"] == "verify_required"
    driver.submit_verification(code="246810")
    page.qr_key = "k9"                                   # 平台在登录页上换了一张码
    assert driver.poll() == {"state": "verifying", "verify_kind": None, "error": ""}
    assert driver.poll()["state"] == "verifying"        # 显示「已过期」也一样：不点刷新
    assert driver.qr_png() == first and "REFRESH" not in page.calls
    assert driver.poll()["state"] == "verifying"        # 跳走了，正向证据还没拿到：仍是「正在验证」，不是「已扫码」
    assert driver.poll()["state"] == "ok"


def test_if_the_platform_never_finishes_after_the_code_it_ends_with_a_clear_error(tmp_path):
    page = FakePage(statuses=["verify:sms", "verify:sms", "waiting"])
    clock = FakeClock()
    driver, _ = make_driver(tmp_path, page, clock=clock)
    driver.start()
    driver.poll()
    driver.submit_verification(code="246810")
    started = clock.now
    states = []
    while True:
        st = driver.poll()
        states.append(st["state"])
        if st["state"] != "verifying":
            break
    assert st["state"] == "error" and "验证通过" in st["error"] and "重新扫码" in st["error"]
    assert clock.now - started >= login_mod.AFTER_VERIFY_WAIT
    assert set(states[:-1]) == {"verifying"}


def test_verify_box_coming_back_after_the_code_asks_for_the_code_again(tmp_path):
    page = FakePage(statuses=["verify:sms", "verify:sms", "waiting", "verify:sms", "waiting"])
    driver, _ = make_driver(tmp_path, page)
    driver.start()
    driver.poll()
    driver.submit_verification(code="246810")
    assert driver.poll()["state"] == "verify_required"
    assert driver.poll()["state"] == "waiting"          # 没再提交过验证码：照常是等扫码


def _password_msg(name):
    return (f"{name}这次要求输入密码验证。网站还没有 HTTPS，为了安全平台不收密码，请过几分钟重新扫码。")


def test_verify_password_ends_login_with_clear_error_and_never_asks_for_password(tmp_path):
    """闸门 ④：只能输密码的验证不让使用者输密码。先试着点一次「短信验证」，点不到就以出错结束；讯息按平台名。"""
    page = FakePage(statuses=["verify:password"])
    page.request_code = "none"                        # 点不到「短信验证」
    driver, _ = make_driver(tmp_path, page)
    driver.start()
    st = driver.poll()
    assert st["state"] == "error" and st["verify_kind"] is None
    assert st["error"] == _password_msg("抖音") and "验证页" not in st["error"]
    assert page.calls.count("REQUEST_CODE") == 1      # 结束前试过一次选短信
    assert driver.poll() == st                        # 结束了就一直是这个结果


def test_password_page_with_sms_option_switches_to_sms_flow(tmp_path):
    """密码页上点到了「短信验证」（option）→ 页面切换可能比 2 秒慢：前两次 poll 仍是密码页不算出错，
    第 3 次变成 verify:sms，照短信流程走。"""
    page = FakePage(statuses=["verify:password", "verify:password", "verify:sms", "verify:sms", "left_login_page"],
                    whoami=[EVIDENCE])
    page.request_code = "option"
    driver, _ = make_driver(tmp_path, page)
    driver.start()
    for _ in range(2):
        st = driver.poll()
        assert st["state"] != "error" and st["verify_kind"] is None
    st = driver.poll()
    assert st == {"state": "verify_required", "verify_kind": "sms", "error": ""}
    assert page.calls.count("REQUEST_CODE") == 2        # 密码页上点一次选项；变成短信页后照旧点「获取验证码」
    driver.submit_verification(code="246810")
    assert driver.poll()["state"] == "ok"


def test_password_page_that_never_switches_ends_with_error_after_the_wait(tmp_path):
    page = FakePage(statuses=["verify:password"])
    page.request_code = "option"                      # 点到了，但页面一直是密码页
    clock = FakeClock()
    driver, _ = make_driver(tmp_path, page, clock=clock)
    driver.start()
    t0 = clock.now
    states = []
    for _ in range(12):
        st = driver.poll()
        states.append(st["state"])
        if st["state"] == "error":
            break
    assert states[0] != "error" and states[-1] == "error" and len(states) >= 4     # 等了几次才放弃
    assert st["error"] == _password_msg("抖音")
    assert 8 <= clock.now - t0 <= 16                  # 约 10 秒
    assert page.calls.count("REQUEST_CODE") == 1      # 只点一次


def test_password_error_names_the_platform(tmp_path):
    page = FakePage(statuses=["verify:password"])
    page.request_code = "none"
    driver, _ = make_driver(tmp_path, page)
    driver.platform = "kuaishou"
    driver.start()
    assert driver.poll()["error"] == _password_msg("快手")


def test_submit_verification_has_no_password_parameter_and_fills_nothing(tmp_path):
    import inspect
    assert "password" not in inspect.signature(login_mod.BrowserLoginDriver.submit_verification).parameters
    page = FakePage(statuses=["verify:sms"])
    driver, _ = make_driver(tmp_path, page)
    driver.start()
    driver.poll()
    with pytest.raises(TypeError):
        driver.submit_verification(password="pw-123456")
    assert not [c for c in page.calls if c.startswith("VERIFY ")]
    with pytest.raises(login_mod.LoginError):
        driver.submit_verification(code="")           # 空的不送
    with pytest.raises(login_mod.LoginError):                    # 送了还停在验证：算没通过
        driver.submit_verification(code="135790")
    assert "135790" not in repr(vars(driver))


def test_verify_js_never_targets_password_inputs():
    js = login_mod._verify_js("sms", "123456")
    assert "kind ===" not in js and "type === 'password'" not in js


def test_profile_renamed_after_success(tmp_path):
    root = tmp_path / "browser"
    name = "acct-douyin-" + hashlib.sha256(EVIDENCE["uid"].encode()).hexdigest()[:16]
    (root / name).mkdir(parents=True)
    (root / name / "old.txt").write_text("上次的资料夹", encoding="utf-8")
    page = FakePage(statuses=["left_login_page"], whoami=[EVIDENCE])
    driver, pool = make_driver(tmp_path, page)
    driver.start()
    temp = driver.profile
    assert temp.exists() and temp.name.startswith("login-")
    assert driver.poll()["state"] == "ok"
    assert driver.result()["session_state"]["profile"] == name
    # 归属还没确认（AccountManager 还没 commit）：旧资料夹不动，临时的还在
    assert temp.exists() and (root / name / "old.txt").exists()
    driver.commit()
    assert not temp.exists()
    assert (root / name / "Cookies").exists() and not (root / name / "old.txt").exists()   # 换成这次登录的资料夹
    assert [p.name for p in root.iterdir()] == [name]     # 旧的、临时的都不留
    driver.commit()                                    # 再调一次没事
    driver.close()
    assert (root / name).exists()                      # 收尾不删已经认领的资料夹


def test_ok_without_commit_leaves_existing_profile_alone(tmp_path):
    """成功了但没 commit（例如号属于别人）：close() 只删临时资料夹，那个号原来的资料夹原封不动。"""
    root = tmp_path / "browser"
    name = login_mod.profile_name("douyin", EVIDENCE["uid"])
    (root / name).mkdir(parents=True)
    (root / name / "old.txt").write_text("别人的资料夹", encoding="utf-8")
    page = FakePage(statuses=["left_login_page"], whoami=[EVIDENCE])
    driver, _ = make_driver(tmp_path, page)
    driver.start()
    assert driver.poll()["state"] == "ok"
    driver.close()
    assert not driver.profile.exists() and (root / name / "old.txt").exists()
    driver.commit()                                    # 关了以后 commit 什么都不做
    assert (root / name / "old.txt").exists()


def test_bounced_back_to_login_page_is_not_success(tmp_path):
    """离开过登录页又被弹回登录页：直接「登录没有生效」，不重新等 20 秒、不导出 cookie。"""
    for back in ("waiting", "scanned", "expired"):
        clock = FakeClock()
        page = FakePage(statuses=["left_login_page", back], whoami=[None])
        driver, _ = make_driver(tmp_path / back, page, clock=clock)
        driver.start()
        assert driver.poll()["state"] == "scanned"
        st = driver.poll()
        assert st == {"state": "error", "verify_kind": None, "error": "登录没有生效，请重新扫码"}, back
        assert clock.now - 1000 < 10                   # 没有再等满 20 秒
        assert page.cookie_reads == 0 and "REFRESH" not in page.calls


def test_closed_driver_stops_and_removes_temp_profile(tmp_path):
    page = FakePage(statuses=["waiting"])
    driver, pool = make_driver(tmp_path, page)
    driver.start()
    assert driver.profile.exists()
    driver.close()
    driver.close()                                     # 可以重复调用
    assert not driver.profile.exists()
    assert pool.closed.count(driver.key) >= 1
    assert driver.poll()["state"] == "error"


def test_agreement_status_stops_login(tmp_path):
    """平台要先勾协议（小黑盒的状态脚本回 agreement）：不替人勾、不重试，登录结束并说清楚原因。"""
    page = FakePage(statuses=["waiting", "agreement"])
    driver, _ = make_driver(tmp_path, page, platform="heybox")
    driver.start()
    assert driver.poll()["state"] == "waiting"
    st = driver.poll()
    assert st["state"] == "error" and st["error"] == login_mod.AGREEMENT
    assert "REFRESH" not in page.calls and not any(c.startswith("VERIFY ") for c in page.calls)
    assert driver.poll()["state"] == "error"             # 结束了就一直是这个结果


def test_old_platform_status_js_unchanged_by_heybox():
    """小黑盒加的「看页面元素算离开登录页」「协议提示」只对小黑盒开：老平台照旧按网址判断、不认 agreement。"""
    for p in ("douyin", "kuaishou", "xiaohongshu", "bilibili"):
        js = LOGIN_SPECS[p]["status_js"]
        assert "new RegExp(C.left).test(location.href)" in js and "agreement" not in js, p
        assert LOGIN_SPECS[p]["switch_js"] == login_mod.SWITCH_JS
    assert login_mod._status_js("^x") == LOGIN_SPECS["douyin"]["status_js"].replace(
        json.dumps({"left": r"^https://creator\.douyin\.com/creator-micro/"}), json.dumps({"left": "^x"}))


def test_browser_restarted_mid_login_is_an_error(tmp_path):
    page = FakePage(statuses=["gone"])
    driver, _ = make_driver(tmp_path, page)
    driver.start()
    st = driver.poll()
    assert st["state"] == "error" and "重新扫码" in st["error"]


def test_result_matches_account_manager_protocol(tmp_path):
    """AccountManager._finish_login 读 uid、nickname、avatar、session_state。"""
    page = FakePage(statuses=["left_login_page"], whoami=[EVIDENCE])
    driver, _ = make_driver(tmp_path, page)
    driver.start()
    driver.poll()
    r = driver.result()
    assert {"uid", "nickname", "avatar", "session_state"} <= set(r)
    assert set(r["session_state"]) == {"cookies", "profile"}


def test_real_specs_are_complete():
    for platform, spec in LOGIN_SPECS.items():
        for k in ("url", "switch_js", "find_qr_js", "status_js", "refresh_js", "request_code_js", "home_url", "home_re"):
            assert isinstance(spec[k], str) and spec[k], (platform, k)
        assert callable(spec["whoami"]) and callable(spec["verify_js"])
        js = spec["verify_js"]("sms", '1"; alert(1); "')
        assert json.dumps('1"; alert(1); "') in js          # 填进页面的值按 JSON 转义


# ---------------------------------------------------------------- 正向证据：Python 外层对页面脚本回答的把关
# （页面脚本本身在真浏览器里测，见 test_real_whoami_scripts_on_stubbed_pages）

class EvalPage:
    def __init__(self, value):
        self.value = value

    def evaluate(self, expr, await_promise=False):
        return self.value

    def url(self):
        return "https://creator.douyin.com/creator-micro/home"


@pytest.mark.parametrize("platform", ["douyin", "kuaishou", "xiaohongshu", "bilibili"])
def test_whoami_wrapper_rejects_answers_without_own_uid(platform):
    """whoami 的 Python 外层（identity）：页面脚本回答里没有像样的 uid 就是 None。"""
    whoami = LOGIN_SPECS[platform]["whoami"]
    assert whoami(EvalPage(None)) is None
    assert whoami(EvalPage({"uid": "", "nickname": "x"})) is None
    assert whoami(EvalPage({"uid": "0"})) is None
    assert whoami(EvalPage("用户未登录")) is None
    got = whoami(EvalPage({"uid": 12345, "nickname": "号", "avatar": None}))
    assert got == {"uid": "12345", "nickname": "号", "avatar": ""}


# ---------------------------------------------------------------- 去敏（白名单：值一律替换，只有 id 形状、结构键枚举、合理范围的计数／时间／状态数字原样）

FW_PHONE = "１３８１２３４５６７８"          # 全角手机号


def test_sanitize_replaces_personal_fields():
    raw = {
        # 常见个人字段
        "status_code": 0, "status_msg": "", "has_more": True, "cursor": "1763390320000", "total_count": 2,
        "user": {"uid": "100000000000001", "sec_uid": "MS4wLjABAAAAfakeA-xY", "nickname": "晓哈哈",
                 "signature": "每天分享", "bind_phone": "137******11", "avatar_thumb": {"url_list": ["https://p11.douyinpic.com/a.jpeg"]},
                 "ip_location": "浙江", "follower_count": 12, "gender": 1, "birthday": "1990-01-02"},
        "comment_info_list": [
            {"comment_id": "@aa1a1AAAA111aaaa11/", "create_time": "1763390320", "digg_count": "0", "level": 1,
             "text": "联系我 13800138000", "user_info": {"screen_name": "小鱼", "user_id": "@iv5/x", "avatar_url": ""},
             "reply_count": "1", "image_list": None},
            {"comment_id": "7000000000000000001", "text": "好", "userName": "TestUserA", "phone": 13700001111},
        ],
        "item": {"title": "三分钟看懂基金定投", "caption": "说明", "desc": "长描述", "sort": "TIME", "xsec_token": "ABx9-_=",
                 "note_url": "http://www.example.com/x", "address": "上海市某路 1 号", "remark": "something private"},
        "Cookie": "sessionid=abc", "headers": {"authorization": "Bearer xyz"},
        "contact": "电话 13900001234", "masked": "139****1234",
        # 第 1 轮审核列的
        "account": "zhangsan", "kwaiAccount": "ks_88888", "at_users": ["小王", "zhangsan"],
        "enterprise_verify_reason": "某某科技有限公司", "alias": "zhangsan", "unique_handle": "zs_2024",
        "qq": 123456789, "contact_int": 8613812345678,
        # 第 2 轮复审列的：组合键名（状态码／类型／计数词压过文字词）
        "source_name": "zhangsan", "show_name": "zhangsan", "role_name": "zhangsan", "tab_name": "zhangsan",
        "type_name": "zhangsan", "status_text": "zhangsan", "app_nickname": "zhangsan", "is_nickname": "zhangsan",
        "can_comment_user": "zhangsan", "user_type": "zhangsan", "platform_user": "zhangsan", "order_title": "MyTitle",
        "share_code": "zhangsan88", "invite_code": "zhangsan88", "verify_code": "8888", "postal_code": 518000,
        "zip_code": 518000, "contact_type": "138.1234.5678",
        # 证件、卡号、联系方式的数字
        "card_number": "6222021234567890123", "idcard_num": "110105194912310021", "idcard_num_int": 110105194912310021,
        "qq_number": "123456789", "qq_num": 123456789, "wechat_number": "88888888", "contact_number": "0755-88889999",
        "im": "123456789", "kwai_no": "123456789",
        # 状态说明里的人名、邮箱、手机号（全角、点号分隔）
        "msg": "张三", "message": "联系 zs@qq.com", "status_msg2": "请联系" + FW_PHONE, "error_msg": "请拨打 138.1234.5678",
        # 计数／时间键下的手机号（全角、点号）
        "fans_count": FW_PHONE, "share_count": "138.1234.5678", "create_time2": FW_PHONE, "created_at": FW_PHONE,
        "phone_in_count": {"fans_count": 13812345678}, "phone_in_time": {"create_time": 13812345678},
        # 分不出类
        "pinyin": "ZHANGSAN", "misc_str": "98765", "mystery_int": 123456789, "born_date": "1990-01-02",
        "born": {"born_date": 19900102},
        # id 键下的手机号（全角、点号、带 86）
        "user_id": "+86 138-1234-5678", "unique_id": "138.1234.5678", "red_id": FW_PHONE,
        # 字典的键名
        "users_by_phone": {"13812345678": {"nickname": "张三"}, FW_PHONE: {"nickname": "李四"},
                           "138.1234.5678": 1, "62220212345678": 2, "nickname": "王五"},
    }
    out = sanitize(raw)
    text = json.dumps(out, ensure_ascii=False)
    for secret in ("晓哈哈", "每天分享", "137******11", "douyinpic", "浙江", "13800138000", "小鱼", "TestUserA",
                   "13700001111", "三分钟", "说明", "长描述", "example.com", "上海", "private", "sessionid", "Bearer",
                   "13900001234", "139****1234", "100000000000001", "MS4wLjABAAAAfakeA", "1990-01-02",
                   "zhangsan", "ks_88888", "小王", "某某科技", "zs_2024", "123456789", "8613812345678", "MyTitle", "8888",
                   "518000", "138.1234.5678", "6222021234567890123", "110105194912310021", "88888888", "0755", "张三",
                   "zs@qq.com", FW_PHONE, "13812345678", "ZHANGSAN", "98765", "19900102", "李四", "王五",
                   "62220212345678", "TIME", "something"):
        assert secret not in text, secret
    # 键名、类型、列表长度保留（顶层键名都不像手机号，照留）
    assert set(out) == set(raw)
    assert len(out["comment_info_list"]) == 2 and out["comment_info_list"][0]["image_list"] is None
    assert out["at_users"] == ["<text len=2>", "<text len=8>"]
    # 字符串一律占位（网址 <url>），手机号、id 键下的手机号是 <phone>
    assert out["user"]["nickname"] == "<text len=3>" and out["item"]["title"] == "<text len=9>"
    assert out["user"]["avatar_thumb"]["url_list"] == ["<url>"] and out["item"]["note_url"] == "<url>"
    assert out["comment_info_list"][0]["create_time"] == "<text len=10>"      # 数字串也是字符串：占位
    assert out["comment_info_list"][0]["user_info"]["avatar_url"] == "<text len=0>"
    assert out["item"]["sort"] == "<text len=4>" and out["Cookie"] == "<text len=13>"
    assert out["headers"] == {"authorization": "<text len=10>"}
    assert out["source_name"] == out["status_text"] == out["is_nickname"] == out["user_type"] == "<text len=8>"
    assert out["msg"] == "<text len=2>" and out["message"] == "<text len=12>"
    assert out["user_id"] == "<phone>"                                          # 不透明 id 下的手机号
    assert out["unique_id"] == "<text len=13>" and out["red_id"] == "<text len=11>"   # 自取账号名：当文字
    # 不在计数／时间／状态键下、或超出合理范围、或像手机号的数字：同位数的 1…1
    assert out["qq"] == 111111111 and out["contact_int"] == 1111111111111
    assert out["postal_code"] == out["zip_code"] == 111111 and out["qq_num"] == 111111111
    assert out["idcard_num_int"] == int("1" * 18) and out["mystery_int"] == 111111111
    assert out["comment_info_list"][1]["phone"] == 11111111111
    assert out["phone_in_count"] == {"fans_count": 11111111111}                   # 计数键：超出范围
    assert out["phone_in_time"] == {"create_time": 11111111111}                   # 时间键：在范围里但像手机号
    assert out["born"] == {"born_date": 11111111}                                 # 生日不算时间
    # 字典键名：像手机号（含全角、点号）或 8 位以上数字的换成 <key len=N>，互不覆盖；其余键名照留
    users = out["users_by_phone"]
    assert len(users) == 5 and "nickname" in users and users["nickname"] == "<text len=2>"
    assert sorted(k for k in users if k.startswith("<key")) == \
        ["<key len=11 #2>", "<key len=11>", "<key len=13>", "<key len=14>"]

    # ---- 复审第 2 轮、控制者裁决第 3 轮
    birth_ms, birth_s = 631152000000, 1000000000
    birth = {"birthdate": birth_ms, "birthtime": birth_s, "Birthdate": birth_ms, "birthDate": birth_ms,
             "birth_date": birth_ms, "dateOfBirth": birth_ms, "bornAt": birth_ms, "born_at": birth_s,
             "birthdayTs": birth_ms, "birthdate_str": "1990-01-01"}
    out = sanitize(birth)
    assert all(out[k] == int("1" * len(str(v))) for k, v in birth.items() if isinstance(v, int)), out   # 生日：数字也换
    assert out["birthdate_str"] == "<text len=10>"
    # 结构键下的纯数字串只放行 6 位以内；更长的：像手机号 → <phone>，否则 <text>（和同键下的整数一致）
    out = sanitize({"type": "13812345678", "level": "8613812345678", "status": "6222021234567890",
                    "media_type": "123456", "note_type": "1234567", "aweme_type": 1234567, "label_type": 123456})
    assert out == {"type": "<phone>", "level": "<phone>", "status": "<text len=16>", "media_type": "123456",
                   "note_type": "<text len=7>", "aweme_type": 1111111, "label_type": 123456}
    # 计数是正面清单：以 num／count 结尾、但不是平台计数词的，按分不出类换成 1…1
    not_counts = ["qqnum", "wxnum", "telnum", "kwai_num", "red_num", "order_num", "serial_num", "contact_num",
                  "phone_num", "card_num", "id_num", "idNum", "qqNum", "QQNum", "wechatnum", "phonenum", "im_num",
                  "ks_num", "user_num", "idcardnum", "mobileNum", "telCount", "qq_count", "vx_num", "share_phone_count"]
    out = sanitize({k: 88889999 for k in not_counts})
    assert all(v == 11111111 for v in out.values()), out
    # 使用者自取的账号名：当文字，形状也不留；不透明 id 照旧留形状（非 ASCII、少见标点→x）
    named = {"unique_id": "zhangsan_1990", "red_id": "zs.1990", "kwaiId": "zhangsan88", "userKwaiId": "ks_zhangsan",
             "short_id": "123456789", "wechat_id": "zhangsan88", "weixin_id": "wx_zs-1990", "email_id": "zs@qq.com",
             "nickname_id": "张三 ❤️", "qq_id": "123456789", "is_qq": 1234567, "has_phone": 1234567,
             "status_qq": 1234567}
    out = sanitize(named)
    assert out == {"unique_id": "<text len=13>", "red_id": "<text len=7>", "kwaiId": "<text len=10>",
                   "userKwaiId": "<text len=11>", "short_id": "<text len=9>", "wechat_id": "<text len=10>",
                   "weixin_id": "<text len=10>", "email_id": "<text len=9>", "nickname_id": "<text len=5>",
                   "qq_id": "<text len=9>", "is_qq": 1111111, "has_phone": 1111111, "status_qq": 1111111}
    out = sanitize({"user_id": "张三丰", "comment_id": "@iv5/x", "open_id": "o13812345678", "uid": "a b#1",
                    "sec_uid": "ＭＳ４ｗ"})
    assert out == {"user_id": "xxx", "comment_id": "@aa1/a", "open_id": "a11111111111", "uid": "axax1",
                   "sec_uid": "aa1a"}
    # 字典键名：含 8 位以上连续数字（去掉分隔符后看；含手机号）就换
    out = sanitize({"tel:13812345678": 1, "u13812345678": 2, "+86 138 1234 5678": 3, "6222 0212": 4,
                    "１２３４５６７８": 5, "1234567": 6, "zhangsan": 7})
    assert sorted(out) == ["1234567", "<key len=12>", "<key len=15>", "<key len=17>", "<key len=8>",
                           "<key len=9>", "zhangsan"]


def test_sanitize_keeps_structure_for_clients():
    """–10 要看懂结构：id 类留形状、结构键的小写枚举值、合理范围的计数／时间／状态数字、布尔和 null 原样。"""
    raw = {
        "status_code": 0, "result": 1, "code": -101, "has_more": True, "is_author": 1, "can_reply": 0,
        "comment_status": 2, "errno": 0, "success": True, "extra": None,
        "cursor": "1763390320000", "max_cursor": 1763390320000, "pcursor": "MTIz", "pcursorV2": "no_more",
        "comments": [{"id": "64f0a1", "comment_id": "@iv5/x", "commentId": "c_88", "user_id": "5f0e", "photoId": 12345,
                      "xsec_token": "ABx9-_=", "sec_uid": "MS4wL_x", "uid": "4974", "cid": "7224",
                      "type": "video", "note_type": "normal", "status": 1, "level": 2, "media_type": 4,
                      "aweme_type": 0, "comment_type": "text", "content_type": "image_1", "label_type": 3,
                      "digg_count": 12, "likedCount": 3, "sub_comment_cnt": 7, "reply_num": 5,
                      "create_time": 1763390320, "timestamp": 1763390320000, "updated_at": 1763390320,
                      "publish_ts": 1763390320, "duration": 15.5, "show_tags": ["is_author"], "image_list": []}],
    }
    out = sanitize(raw)
    for k in ("status_code", "result", "code", "has_more", "is_author", "can_reply", "comment_status", "errno",
              "success", "extra"):
        assert out[k] == raw[k], k
    assert out["cursor"] == "1" * 13 and out["pcursor"] == "aaaa" and out["pcursorV2"] == "aa_aaaa"
    assert out["max_cursor"] == int("1" * 13)                         # id 类键下的数字：同位数 1…1
    c, rc = out["comments"][0], raw["comments"][0]
    assert (c["id"], c["comment_id"], c["commentId"], c["user_id"]) == ("11a1a1", "@aa1/a", "a_11", "1a1a")
    assert (c["xsec_token"], c["sec_uid"], c["uid"], c["cid"]) == ("aaa1-_=", "aa1aa_a", "1111", "1111")
    assert c["photoId"] == 11111                                       # id 的数字：同位数 1…1
    for k in ("type", "note_type", "status", "level", "media_type", "aweme_type", "comment_type", "content_type",
              "label_type", "digg_count", "likedCount", "sub_comment_cnt", "reply_num", "create_time", "timestamp",
              "updated_at", "publish_ts"):
        assert c[k] == rc[k], k
    assert c["duration"] == 11.0 and c["show_tags"] == ["<text len=9>"] and c["image_list"] == []
    # 结构键也要值像枚举：大写、太长、带别的字符的照样替换；计数／时间／状态超出合理范围的换掉
    odd = sanitize({"type": "Video", "status": "a" * 17, "note_type": "a-b", "digg_count": 10 ** 9, "create_time": 123,
                    "timestamp": 3 * 10 ** 12, "status_code": 10 ** 7, "level": 12345678})
    assert odd == {"type": "<text len=5>", "status": "<text len=17>", "note_type": "<text len=3>",
                   "digg_count": 1111111111, "create_time": 111, "timestamp": 1111111111111,
                   "status_code": 11111111, "level": 11111111}


def test_sanitize_does_not_change_input_and_handles_odd_values():
    raw = {"like_count": [1, 2.5, None, True, "x"], "nested": [[{"nickname": "张三"}]], "": "", 7: "seven",
           "misc": [3.5, -42], 12345678901234: {"a": 1}}
    before = json.dumps(raw, ensure_ascii=False, default=str)
    out = sanitize(raw)
    assert json.dumps(raw, ensure_ascii=False, default=str) == before
    assert out["like_count"] == [1, 2.5, None, True, "<text len=1>"]     # 计数键：数字留着，字符串照样占位
    assert out["nested"] == [[{"nickname": "<text len=2>"}]]
    assert out[7] == "<text len=5>" and out[""] == "<text len=0>"
    assert out["misc"] == [1.0, -11]                                    # 分不出类的数字：同位数 1…1，类型不变
    assert out["<key len=14>"] == {"a": 1}                              # 长数字键名换掉；键 a 不是计数，值 1→1


# ---------------------------------------------------------------- 采样：只读白名单、写出的文件已去敏

class SamplerPage:
    """假页面：记下每个请求（方法、路径），按路径回答带个人信息的 JSON。"""

    def __init__(self, answers):
        self.answers = answers
        self.requests: list[tuple[str, str]] = []
        self.visited: list[str] = []
        self.clicks: list[str] = []

    def goto(self, url, wait_seconds=6):
        self.visited.append(url)

    def _hit(self, path):
        """页面自己发的一个请求的响应（快手 cp 是 POST、带请求体；小红书 edith 是 GET）。"""
        if path.startswith("/rest/cp/"):
            self.requests.append(("POST", path))
            return {"url": f"https://cp.kuaishou.com{path}", "status": 200, "post": json.dumps({"photoId": "p0", "pcursor": ""}),
                    "text": json.dumps(self.answers[path], ensure_ascii=False)}
        self.requests.append(("GET", path))
        return {"url": f"https://edith.xiaohongshu.com{path}?num=30&cursor=", "status": 200,
                "text": json.dumps(self.answers[path], ensure_ascii=False)}

    def capture(self, url, paths, wait_seconds=15):
        """页面自己发的请求：打开 url，页面「发出」answers 里有的那些路径（快手页面打开时只取作品列表，
        answers 里有 "load" 时按它）。"""
        self.visited.append(url)
        load = self.answers.get("load")
        return [self._hit(p) for p in paths if p in self.answers and (load is None or p in load)]

    def click_capture(self, element_js, paths, wait_seconds=15):
        """点了页面上的东西（快手：选作品、展开回复），页面「发出」answers 里有的那些路径。"""
        self.clicks.append(element_js)
        return [self._hit(p) for p in paths if p in self.answers]

    def screenshot(self):
        return b"\x89PNG"

    def url(self):
        return self.visited[-1] if self.visited else ""

    def _answer(self, method, path):
        self.requests.append((method, path))
        return {"status": 200, "text": json.dumps(self.answers.get(path, {}), ensure_ascii=False)}

    def fetch(self, url, method="GET", body=None, headers=None):
        from urllib.parse import urlsplit
        return self._answer(method, urlsplit(url).path)

    def evaluate(self, expr, await_promise=False):
        from sph_reply.platforms import probe
        if expr == probe.XHS_STATE_NOTES_JS:                 # 读页面上已有的数据，不是请求
            return self.answers.get("state")
        if expr == probe.KS_RESOURCES_JS:                    # 浏览器记的资源列表，不是请求
            return ["cp.kuaishou.com/rest/cp/creator/comment/photoList"]
        if expr == probe.KS_DOM_JS:
            return "body [1]"
        raise AssertionError("采样不该执行别的页面脚本")


PERSON = {"nickname": "真名小王", "content": "我的电话 13800138000", "avatar": "https://img.example/a.jpg"}
SAMPLER_ANSWERS = {
    "douyin": {
        "/aweme/v1/creator/item/list/": {"item_info_list": [{"item_id": f"@x{i}", "title": "我的作品"} for i in range(5)]},
        "/aweme/v1/creator/comment/list/": {"comment_info_list": [{"comment_id": "@c1", "reply_count": "2", "text": "真名小王说的"}]},
        "/aweme/v1/creator/comment/reply/list": {"comment_info_list": [{"comment_id": "@r1", "user_info": PERSON}]},
    },
    "kuaishou": {                     #  真号样本的形状：页面打开时发 comment/home + commentList
        "load": ["/rest/cp/creator/comment/home", "/rest/cp/creator/comment/commentList"],
        "/rest/cp/creator/comment/home": {"result": 1, "data": {"photo": {"photoId": "p0", "title": "我的作品"}}},
        "/rest/cp/creator/comment/photoList": {"result": 1, "data": {
            "photoList": [{"photoId": f"p{i}", "title": "我的作品"} for i in range(5)], "pcursor": 1, "totalCount": 5}},
        "/rest/cp/creator/comment/commentList": {"result": 1, "data": {"list": [{"commentId": 1, "subCommentCount": 3, **PERSON}]}},
        "/rest/cp/creator/comment/subCommentList": {"result": 1, "data": {"list": [{"commentId": 2, **PERSON}]}},
    },
    "xiaohongshu": {
        "/api/sns/web/v1/user_posted": {"success": True, "data": {"notes": [{"note_id": f"n{i}", "xsec_token": "AB=", "display_title": "我的作品"} for i in range(5)]}},
        "/api/sns/web/v2/comment/page": {"success": True, "data": {"comments": [{"id": "c1", "sub_comment_count": "2", "user_info": PERSON}]}},
        "/api/sns/web/v2/comment/sub/page": {"success": True, "data": {"comments": [{"id": "s1", "user_info": PERSON}]}},
    },
}


@pytest.mark.parametrize("platform", ["douyin", "kuaishou", "xiaohongshu"])
def test_samplers_only_call_read_only_endpoints(tmp_path, monkeypatch, platform):
    from sph_reply.platforms import probe
    monkeypatch.setattr(probe.time, "sleep", lambda s: None)
    page = SamplerPage(SAMPLER_ANSWERS[platform])
    posts, comments = probe.SAMPLERS[platform](page, "uid-1")
    assert page.requests and set(page.requests) <= probe.READ_ONLY[platform]
    assert len(posts) == 1
    # 最多 3 个作品的评论第一页 ＋ 一次楼中楼（小红书只读页面自己的请求，楼中楼要点「展开」才发，不采；
    # 快手每打开一次评论管理页记两条：comment/home ＋ commentList）
    expected = {"douyin": probe.MAX_POSTS + 1, "kuaishou": 2 * probe.MAX_POSTS + 1, "xiaohongshu": probe.MAX_POSTS}[platform]
    assert len(comments) == expected
    paths = probe._write_samples(tmp_path, platform, posts, comments)
    assert [p.name for p in paths] == [f"{platform}-posts.json", f"{platform}-comments.json"]
    text = "".join(p.read_text(encoding="utf-8") for p in paths)
    for secret in ("真名小王", "13800138000", "img.example", "我的作品", "_json"):
        assert secret not in text, secret
    data = json.loads(paths[1].read_text(encoding="utf-8"))
    assert data["platform"] == platform and len(data["requests"]) == expected


def test_kuaishou_sampler_reads_the_pages_own_requests(tmp_path, monkeypatch):
    """快手采样只读页面自己发的请求（不用页面的 $http 自己发）。评论管理页打开时页面自己取最新作品
    （comment/home）和它的评论（commentList）；有楼中楼就点一次「展开查看N条回复」；点「选择视频」读作品列表；
    别的作品（总共最多 3 个）打开 评论管理页?photoId=… 读。只点这两样，不执行别的页面脚本。
    请求体（页面发的 JSON）当参数去敏写进样本；截图、结构提纲、请求过的路径只写进本机排查目录。"""
    from sph_reply.platforms import probe
    monkeypatch.setattr(probe.time, "sleep", lambda s: None)
    page = SamplerPage(SAMPLER_ANSWERS["kuaishou"])
    debug = tmp_path / "probe"
    posts, comments = probe.sample_kuaishou(page, "uid-1", debug_dir=debug)
    assert page.visited == [probe.KS_COMMENT_PAGE, probe.ks_photo_page("p1"), probe.ks_photo_page("p2")]
    assert page.clicks == [probe.KS_EXPAND_JS, probe.KS_VIDEO_BTN_JS]
    assert page.requests == [("POST", probe.KS_HOME), ("POST", probe.KS_COMMENTS), ("POST", probe.KS_SUBS),
                             ("POST", probe.KS_PHOTOS), ("POST", probe.KS_HOME), ("POST", probe.KS_COMMENTS),
                             ("POST", probe.KS_HOME), ("POST", probe.KS_COMMENTS)]
    assert posts[0]["request"]["path"] == probe.KS_PHOTOS
    assert set(comments[0]["request"]["params"]) == {"photoId", "pcursor"}
    assert (debug / "kuaishou-requests.txt").read_text(encoding="utf-8").endswith("/photoList")
    for name in ("comment-page", "video-list", "expanded"):
        assert (debug / f"kuaishou-{name}.png").exists() and (debug / f"kuaishou-{name}-dom.txt").exists()


def test_kuaishou_sampler_says_when_the_account_has_no_works(monkeypatch):
    """真号：还没发作品的号，comment/home 的 data 里没有 photo，点「选择视频」页面只提示「暂无作品」。"""
    from sph_reply.platforms import probe
    monkeypatch.setattr(probe.time, "sleep", lambda s: None)
    page = SamplerPage({"load": [probe.KS_HOME], probe.KS_HOME: {"result": 1, "data": {"userFunctionTag": 1}}})
    posts, comments = probe.sample_kuaishou(page, "uid-1")
    assert page.visited == [probe.KS_COMMENT_PAGE] and page.clicks == [probe.KS_VIDEO_BTN_JS]
    assert posts[0]["status"] == 0 and "没有作品" in posts[0]["_error"]
    assert [r["request"]["path"] for r in comments] == [probe.KS_HOME]


def test_kuaishou_photo_page_puts_the_work_id_in_the_address():
    from sph_reply.platforms import probe
    assert probe.ks_photo_page("3x a&b") == probe.KS_COMMENT_PAGE + "?photoId=3x+a%26b"


def test_xiaohongshu_sampler_reads_the_pages_own_requests(monkeypatch):
    """自己签名 fetch edith（只带 X-s/X-t）回 300011「Account abnormal」。改成和页面一样：打开自己的主页、
    笔记页，只读页面自己发出的 user_posted、comment/page 的响应；不自己拼请求、不执行别的页面脚本。"""
    from urllib.parse import parse_qs, urlsplit
    from sph_reply.platforms import probe
    monkeypatch.setattr(probe.time, "sleep", lambda s: None)
    page = SamplerPage(SAMPLER_ANSWERS["xiaohongshu"])
    posts, comments = probe.sample_xiaohongshu(page, "uid-1")
    assert page.visited[0] == "https://www.xiaohongshu.com/user/profile/uid-1"
    notes = page.visited[1:]
    assert [urlsplit(u).path for u in notes] == ["/explore/n0", "/explore/n1", "/explore/n2"]
    assert parse_qs(urlsplit(notes[0]).query) == {"xsec_token": ["AB="], "xsec_source": ["pc_user"]}
    assert page.requests == [("GET", probe.XHS_POSTED)] + [("GET", probe.XHS_COMMENTS)] * 3
    assert posts[0]["request"]["path"] == probe.XHS_POSTED and posts[0]["status"] == 200
    assert set(posts[0]["request"]["params"]) == {"num", "cursor"}          # 参数取自页面发的请求


def test_xiaohongshu_sampler_falls_back_to_notes_already_on_the_page(monkeypatch):
    """主页第一页笔记可能直接渲染在页面里（不发 user_posted）：读页面上已有的 __INITIAL_STATE__ 里的笔记再去笔记页；
    页面没发的请求记一条 status 0、写明页面停在哪。"""
    from urllib.parse import urlsplit
    from sph_reply.platforms import probe
    monkeypatch.setattr(probe.time, "sleep", lambda s: None)
    answers = {k: v for k, v in SAMPLER_ANSWERS["xiaohongshu"].items() if k != probe.XHS_POSTED}
    answers["state"] = {"notes": [{"id": "n7", "xsecToken": "CD=", "noteCard": {"displayTitle": "我的作品"}}]}
    page = SamplerPage(answers)
    posts, comments = probe.sample_xiaohongshu(page, "uid-1")
    assert posts[0]["status"] == 0 and "页面没有发这个请求" in posts[0]["_error"]
    assert posts[1]["request"]["method"] == "PAGE" and posts[1]["status"] == 200
    assert [urlsplit(u).path for u in page.visited[1:]] == ["/explore/n7"] and len(comments) == 1
    assert "我的作品" not in json.dumps(probe._public(posts), ensure_ascii=False)


def test_xiaohongshu_sampler_picks_the_notes_not_a_longer_image_list(monkeypatch):
    """真号实测：主页数据里有 2 篇笔记，每篇封面 cover.infoList 有 3 张图。按「最长的列表」挑，挑到的是封面图片列表
    （没有笔记 id），结果一篇笔记都没打开、评论样本是空的。要挑元素带笔记 id 的那个列表。"""
    from urllib.parse import urlsplit
    from sph_reply.platforms import probe
    monkeypatch.setattr(probe.time, "sleep", lambda s: None)
    answers = {k: v for k, v in SAMPLER_ANSWERS["xiaohongshu"].items() if k != probe.XHS_POSTED}
    cover = {"infoList": [{"imageScene": "WB_PRV", "url": "https://img.example/1.jpg"} for _ in range(3)]}
    answers["state"] = {"notes": [{"id": f"n{i}", "xsecToken": "CD=", "noteCard": {"noteId": f"n{i}", "cover": cover}}
                                  for i in (7, 8)]}
    page = SamplerPage(answers)
    posts, comments = probe.sample_xiaohongshu(page, "uid-1")
    assert [urlsplit(u).path for u in page.visited[1:]] == ["/explore/n7", "/explore/n8"]
    assert len(comments) == 2 and all(c["status"] == 200 for c in comments)


def test_xiaohongshu_sampler_stops_when_no_notes_anywhere(monkeypatch):
    from sph_reply.platforms import probe
    monkeypatch.setattr(probe.time, "sleep", lambda s: None)
    page = SamplerPage({})
    posts, comments = probe.sample_xiaohongshu(page, "uid-1")
    assert [p["status"] for p in posts] == [0, 0] and comments == [] and page.visited == [
        "https://www.xiaohongshu.com/user/profile/uid-1"]


def test_douyin_sub_comment_request_matches_the_creator_page(monkeypatch):
    """实测：创作者中心点「查看N条回复」发的是 GET /aweme/v1/creator/comment/reply/list
    （结尾没有斜杠），参数 cursor、count、comment_id、aid，不带 item_id。采样要发一模一样的请求。"""
    from urllib.parse import parse_qs, urlsplit
    from sph_reply.platforms import probe
    monkeypatch.setattr(probe.time, "sleep", lambda s: None)
    urls: list[str] = []
    page = SamplerPage(SAMPLER_ANSWERS["douyin"])
    real_fetch = page.fetch
    page.fetch = lambda url, **kw: (urls.append(url), real_fetch(url, **kw))[1]
    probe.sample_douyin(page, "uid-1")
    sub = [u for u in urls if "/reply/" in u or u.split("?")[0].endswith("/reply/list")]
    assert len(sub) == 1
    assert urlsplit(sub[0]).path == "/aweme/v1/creator/comment/reply/list"
    q = parse_qs(urlsplit(sub[0]).query)
    assert set(q) == {"cursor", "count", "comment_id", "aid"}
    assert q["comment_id"] == ["@c1"] and q["cursor"] == ["0"] and q["count"] == ["10"] and q["aid"] == ["2906"]


def test_read_only_guard_refuses_anything_else():
    from sph_reply.platforms.probe import NotReadOnly, check_read_only
    check_read_only("douyin", "GET", "/aweme/v1/creator/comment/list/")
    for platform, method, path in (("douyin", "POST", "/aweme/v1/creator/comment/list/"),
                                   ("douyin", "GET", "/aweme/v1/creator/comment/reply"),
                                   ("kuaishou", "POST", "/rest/cp/creator/comment/add"),
                                   ("xiaohongshu", "GET", "/api/sns/web/v1/comment/post"),
                                   ("taobao", "GET", "/")):
        with pytest.raises(NotReadOnly):
            check_read_only(platform, method, path)


# ---------------------------------------------------------------- 真浏览器

real_browser = pytest.mark.skipif(not SPH_TEST_BROWSER, reason="设 SPH_TEST_BROWSER=1 才跑真浏览器")
CHROMIUM = ROOT / "spikes" / "browser109" / "chrome-win" / "chrome.exe"


def _real_pool(tmp_path):
    from sph_reply.browser.pool import BrowserPool
    pool = BrowserPool({"browser": {"chrome_path": str(CHROMIUM), "profile_root": str(tmp_path / "browser")}}, ROOT)
    pool.start()
    return pool


@real_browser
@pytest.mark.parametrize("platform", ["douyin", "kuaishou", "xiaohongshu", "bilibili", "heybox"])
def test_real_login_page_gives_qr_png(tmp_path, platform):
    """联网、不扫码：真登录页拿到二维码 PNG，状态是等待扫码，真正向证据脚本在未登录的页面上回答 None。"""
    pool = _real_pool(tmp_path)
    try:
        driver = BrowserLoginDriver(platform, pool, pool.profile_root)
        try:
            driver.start()
            png = driver.qr_png()
            assert png and png.startswith(PNG) and len(png) > 1000
            (tmp_path / f"{platform}-qr.png").write_bytes(png)
            st = driver.poll()
            assert st["state"] == "waiting", st                  # 没扫码：等待扫码
            with pool.page(driver.key, driver.profile) as page:
                assert LOGIN_SPECS[platform]["whoami"](page) is None     # 没登录：拿不到 uid
        finally:
            driver.close()
        assert not driver.profile.exists()
    finally:
        pool.stop()
        shutil.rmtree(tmp_path / "browser", ignore_errors=True)


_BLANK = b"<!doctype html><html><head><meta charset='utf-8'></head><body><div id='app'></div></body></html>"


class _Blank(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(_BLANK)))
        self.end_headers()
        self.wfile.write(_BLANK)

    def log_message(self, *args):
        pass


def _stub_fetch(routes):
    """把页面的 fetch 换成按网址片段回答固定 JSON（不联网）。"""
    return ("(() => { const R = " + json.dumps(routes, ensure_ascii=False) + ";"
            " window.fetch = async (u) => { for (const [k, v] of Object.entries(R)) if (String(u).includes(k))"
            " return {status: 200, json: async () => v, text: async () => JSON.stringify(v)};"
            " throw new TypeError('no route ' + u); }; return true; })()")


def _stub_kuaishou(mode):
    """页面 axios（window.$http）的替身；vuex 给了就在 #app 上挂一个已登录的 Vuex 用户。"""
    return ("(() => { const M = " + json.dumps(mode, ensure_ascii=False) + ";"
            " if (!M.no_http) { const h = function () {}; h.post = async () => { if (M.throw) throw new Error('未登录'); return M.resp; };"
            " window.$http = h; }"
            " if (M.vuex) document.querySelector('#app').__vue__ = {$store: {state: {user: M.vuex}}};"
            " return true; })()")


XHS_SIGN = "(() => { window._webmsxyw = (p) => ({'X-s': 'XYW_x', 'X-t': 1}); return true; })()"
GOOD_SELF = {"success": True, "code": 0, "data": {"basic_info": {"nickname": "小号", "images": "https://img/a.jpg"},
                                                  "result": {"success": True}}}

WHOAMI_CASES = [
    # (平台, 要装的替身脚本, 期望)
    ("douyin", [_stub_fetch({"media/user/info": {"status_code": 8, "status_msg": "用户未登录"}})], None),
    ("douyin", [_stub_fetch({"media/user/info": {"status_code": 0, "user": {
        "uid": "111", "nickname": "抖号", "avatar_thumb": {"url_list": ["https://p/a.jpg"]}}}})],
     {"uid": "111", "nickname": "抖号", "avatar": "https://p/a.jpg"}),
    # media/user/info 没有 uid：不退到别的接口（即使别的接口有 uid）
    ("douyin", [_stub_fetch({"media/user/info": {"status_code": 0, "user": {"nickname": "抖号"}},
                             "pc/user/info": {"status_code": 0, "uid": "222"}})], None),
    ("kuaishou", [_stub_kuaishou({"throw": True})], None),
    ("kuaishou", [_stub_kuaishou({"resp": {"config": {}, "data": {"result": 109, "loginUrl": "x"}}})], None),
    ("kuaishou", [_stub_kuaishou({"resp": {"config": {}, "data": {"result": 1, "data": {
        "userId": 42, "userName": "快号", "userAvatar": "https://k/a.jpg"}}}})],
     {"uid": "42", "nickname": "快号", "avatar": "https://k/a.jpg"}),
    # 返回里没有 result（拦截器拆过包之类）：一律不算，严格要 result === 1
    ("kuaishou", [_stub_kuaishou({"resp": {"userId": 7, "userName": "拆包"}})], None),
    ("kuaishou", [_stub_kuaishou({"resp": {"config": {}, "data": {"userId": 7}}})], None),
    # result==1 但返回里没有 userId：不拿页面 Vuex 里的 userId 补
    ("kuaishou", [_stub_kuaishou({"resp": {"config": {}, "data": {"result": 1, "data": {}}},
                                  "vuex": {"logined": True, "userId": 999}})], None),
    ("kuaishou", [_stub_kuaishou({"resp": {"config": {}, "data": {"result": 2, "data": {"userId": 5}}}})], None),
    ("kuaishou", [_stub_kuaishou({"no_http": True, "vuex": {"logined": True, "userId": 999}})], None),
    ("xiaohongshu", [XHS_SIGN, _stub_fetch({"user/selfinfo": GOOD_SELF, "user/me": {
        "success": True, "data": {"user_id": "5f0e1d2c", "guest": False, "nickname": "我"}}})],
     {"uid": "5f0e1d2c", "nickname": "小号", "avatar": "https://img/a.jpg"}),
    ("xiaohongshu", [XHS_SIGN, _stub_fetch({"user/selfinfo": {"success": False, "code": -101}, "user/me": {
        "success": True, "data": {"user_id": "5f0e1d2c", "guest": False}}})], None),
    ("xiaohongshu", [XHS_SIGN, _stub_fetch({"user/selfinfo": GOOD_SELF, "user/me": {
        "success": True, "data": {"user_id": "guest1", "guest": True}}})], None),
    # 页面上没有签名函数：不退到创作者 galaxy 接口
    ("xiaohongshu", [_stub_fetch({"galaxy/user/info": {"success": True, "data": {"userId": "g1", "userName": "x"}}})], None),
]


@real_browser
def test_real_whoami_scripts_on_stubbed_pages(tmp_path):
    """真浏览器里跑三个平台真正的正向证据脚本：本机空白页上把平台接口换成固定回答（不联网），
    核对成功判据（要自己的 uid、只认一个来源、不拿页面状态补）。"""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Blank)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    pool = _real_pool(tmp_path)
    try:
        with pool.page("whoami", pool.profile_root / "whoami") as page:
            for platform, stubs, want in WHOAMI_CASES:
                page.goto(url, wait_seconds=10)
                for js in stubs:
                    assert page.evaluate(js) is True
                assert LOGIN_SPECS[platform]["whoami"](page) == want, (platform, stubs)
    finally:
        pool.stop()
        server.shutdown()
        shutil.rmtree(tmp_path / "browser", ignore_errors=True)


# ---------------------------------------------------------------- 开放抖音前的闸门

def test_douyin_xiaohongshu_kuaishou_have_clients():
    """快手、B站、小黑盒有客户端了；线上开不开看 config.server.toml 的 enabled（下一个测试管住）。"""
    from sph_reply.platforms import CLIENT_PLATFORMS
    assert CLIENT_PLATFORMS == frozenset({"channels", "douyin", "kuaishou", "xiaohongshu", "bilibili", "heybox"})


def test_channels_only_config_still_builds_no_pool(tmp_path):
    """只开视频号的旧行为不变：不建浏览器池、不找 chrome。"""
    from sph_reply import cli
    cfg = C.load_config()
    assert cfg["platforms"]["enabled"] == ["channels"]
    assert cli.browser_needed(cfg) is False and cli.make_pool(cfg, tmp_path) is None


def test_new_douyin_account_never_auto_sends_without_approval(tmp_path, monkeypatch):
    """新绑定的抖音号回复方式一定是「审核后发」：就算全局配置写的是 auto／delay 也一样。"""
    page = FakePage(statuses=["left_login_page"], whoami=[EVIDENCE])
    m, storage, root, drivers = _douyin_manager(tmp_path, monkeypatch, page)
    m.file_cfg["reply"]["mode"] = "auto"
    lid = m.start_login("douyin", owner_id=1)
    assert m.login_status(lid)["state"] == "ok"
    acct = storage.find_account("douyin", EVIDENCE["uid"])
    aid = int(acct["id"])
    assert storage.get_setting(f"account:{aid}", "overrides") == {"reply": {"mode": "review"}}
    assert storage.effective_config(m.file_cfg, aid)["reply"]["mode"] == "review"
    assert C.DEFAULTS["reply"]["mode"] == "review"


def test_login_modal_has_no_password_input_and_only_sends_a_code():
    """前端：扫码弹窗里不再有密码输入框，提交验证只送 code。"""
    js = (ROOT / "sph_reply" / "webui" / "app.js").read_text(encoding="utf-8")
    form = js[js.index("const verifyForm = st =>"):js.index("const show = st =>")]
    assert "password" not in form and "密码" not in form
    assert "{code: value}" in form
