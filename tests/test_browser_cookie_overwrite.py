"""浏览器启动时写 cookie：资料夹里已经有更新的同名 cookie（页面自己续过的登录）就不拿库里更早的那份盖掉。

服务器重启后浏览器重新启动，池会把库里存的 cookie 写进去；那份是上次存库时的，资料夹里的可能已被页面续期过。
"""
from __future__ import annotations

from sph_reply.browser.pool import drop_older_cookies

from test_browser import fake, make_pool, prof  # noqa: F401  (fake 是 fixture)

D = ".douyin.com"


def ck(name="sessionid", value="v", exp=1000.0, domain=D, path="/", **kw):
    c = {"name": name, "value": value, "domain": domain, "path": path, **kw}
    if exp is not None:
        c["expires"] = exp
    return c


# ---- 纯函数 ----

def test_browser_cookie_that_expires_later_is_kept_and_ours_is_not_written():
    assert drop_older_cookies([ck(value="old", exp=1000)], [ck(value="new", exp=2000)]) == []


def test_ours_is_written_when_it_expires_later_or_at_the_same_time_or_the_browser_has_none():
    mine = [ck(value="scan", exp=3000)]
    assert drop_older_cookies(mine, [ck(value="old", exp=2000)]) == mine          # 重新扫码：更晚，照写
    assert drop_older_cookies([ck(exp=2000)], [ck(exp=2000)]) == [ck(exp=2000)]    # 一样晚：照写
    assert drop_older_cookies(mine, []) == mine and drop_older_cookies(mine, None) == mine


def test_session_cookies_cannot_be_ordered_so_ours_is_written():
    # 浏览器的是会话 cookie（带 session 标记或到期时间 ≤ 0），或者我们这份没有到期时间：分不出新旧，照旧写
    assert drop_older_cookies([ck(exp=1000)], [ck(exp=-1, session=True)]) == [ck(exp=1000)]
    assert drop_older_cookies([ck(exp=None)], [ck(exp=9999)]) == [ck(exp=None)]


def test_only_the_same_name_domain_and_path_are_compared():
    have = [ck(name="sessionid", exp=9999)]
    mine = [ck(name="sid_tt", exp=1000), ck(name="sessionid", exp=1000, domain="www.douyin.com"),
            ck(name="sessionid", exp=1000, path="/x"), ck(name="sessionid", exp=1000)]
    assert drop_older_cookies(mine, have) == mine[:3]                              # 只有第四个（全同）被去掉


def test_cookie_without_a_path_counts_as_slash():
    mine = [{"name": "a", "value": "1", "domain": D, "expires": 10}]
    assert drop_older_cookies(mine, [ck(name="a", exp=99, path="/")]) == []


# ---- 池 ----

def sent(fake_server):
    return [m["params"]["cookies"] for m in fake_server.received if m["method"] == "Storage.setCookies"]


def test_pool_does_not_overwrite_newer_cookies_in_the_profile(tmp_path, fake):   # noqa: F811
    pool, _ = make_pool(tmp_path, fake)
    fake.results["Storage.getCookies"] = {"cookies": [
        ck(name="sessionid", value="NEW", exp=5000, size=9, session=False),
        ck(name="other", value="x", exp=100)]}
    try:
        with pool.page("a", prof(pool, "p"), cookies=[ck(name="sessionid", value="OLD", exp=1000),
                                                      ck(name="other", value="y", exp=200),
                                                      ck(name="fresh", value="z", exp=300)]):
            pass
        assert [[c["name"] for c in batch] for batch in sent(fake)] == [["other", "fresh"]]
    finally:
        pool.stop()


def test_pool_skips_set_cookies_when_the_profile_has_everything_newer(tmp_path, fake):   # noqa: F811
    pool, _ = make_pool(tmp_path, fake)
    fake.results["Storage.getCookies"] = {"cookies": [ck(value="NEW", exp=5000)]}
    try:
        with pool.page("a", prof(pool, "p"), cookies=[ck(value="OLD", exp=1000)]):
            pass
        assert sent(fake) == []
    finally:
        pool.stop()


def test_pool_still_writes_everything_when_the_profile_cookies_cannot_be_read(tmp_path, fake):   # noqa: F811
    pool, _ = make_pool(tmp_path, fake)
    fake.errors["Storage.getCookies"] = "boom"
    try:
        with pool.page("a", prof(pool, "p"), cookies=[ck(value="OLD", exp=1000)]):
            pass
        assert [c["value"] for c in sent(fake)[0]] == ["OLD"]
    finally:
        pool.stop()
