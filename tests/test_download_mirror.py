"""微信安装包改从腾讯官方地址下载时的核对（sph_reply/download_mirror.py）。不连外网：HEAD 全部打桩。"""
import logging
import ssl
import time

from sph_reply import download_mirror
from sph_reply.download_mirror import WechatMirror, head_request

URL = "https://dldir1v6.qq.com/weixin/Universal/Windows/WeChatWin_4.1.13.exe"
LM = "Wed, 09 Sep 2026 02:21:00 GMT"
ITEM = {"key": "wechat", "file": "WeChatWin_4.1.13.exe", "version": "4.1.13", "size": 256020400}
OK = (200, {"content-length": "256020400", "last-modified": LM})


class FakeHead:
    """假的 HEAD：记下每次调用，按设定返回结果或抛出异常。"""

    def __init__(self, result=OK):
        self.result = result
        self.calls = []

    def __call__(self, url, timeout):
        self.calls.append((url, timeout))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def section(url=URL, lm=LM):
    return {"dir": "data/downloads", "wechat_url": url, "wechat_last_modified": lm}


def mirror(head, clock=None):
    m = WechatMirror.from_config(section(), head=head, clock=clock or Clock())
    assert m is not None
    return m


def test_healthy_returns_tencent_url():
    head = FakeHead()
    assert mirror(head).url_for(ITEM) == URL
    assert head.calls == [(URL, 5.0)]


def test_falls_back_when_tencent_changed_or_gone():
    results = [
        (404, {}),
        (301, {"location": "https://x.qq.com/a.exe"}),
        (200, {"content-length": "256020399", "last-modified": LM}),
        (200, {"content-length": "256020400", "last-modified": "Thu, 10 Sep 2026 02:21:00 GMT"}),
        (200, {"last-modified": LM}),
        (200, {"content-length": "abc", "last-modified": LM}),
        TimeoutError("slow"),
        OSError("refused"),
    ]
    for result in results:
        head = FakeHead(result)
        assert mirror(head).url_for(ITEM) is None, result
        assert len(head.calls) == 1


def test_version_must_match_server_copy():
    head = FakeHead()
    assert mirror(head).url_for({**ITEM, "version": "4.1.15"}) is None
    assert head.calls == []                        # 版本对不上，连腾讯都不问


def test_success_is_cached_for_an_hour():
    head, clock = FakeHead(), Clock()
    m = mirror(head, clock)
    assert m.url_for(ITEM) == URL
    assert m.url_for(ITEM) == URL
    assert len(head.calls) == 1
    clock.t += 3601
    assert m.url_for(ITEM) == URL
    assert len(head.calls) == 2


def test_failure_is_cached_for_ten_minutes():
    head, clock = FakeHead(TimeoutError("slow")), Clock()
    m = mirror(head, clock)
    assert m.url_for(ITEM) is None
    clock.t += 599
    assert m.url_for(ITEM) is None
    assert len(head.calls) == 1                    # 10 分钟内后面的人不再等
    clock.t += 2
    assert m.url_for(ITEM) is None
    assert len(head.calls) == 2


def test_from_config_rejects_bad_settings(caplog):
    caplog.set_level(logging.WARNING, logger="sph_reply.download_mirror")
    assert WechatMirror.from_config(section(url="")) is None
    assert WechatMirror.from_config({"dir": "data/downloads"}) is None
    assert not caplog.records                      # 没配地址不是错误，不记警告

    bad = [
        "http://dldir1v6.qq.com/weixin/Universal/Windows/WeChatWin_4.1.13.exe",
        "https://evil.example/weixin/Universal/Windows/WeChatWin_4.1.13.exe",
        "https://dldir1v6.qq.com/weixin/Universal/Windows/WeChatWin_4.2.0.exe",
        "https://dldir1v6.qq.com/weixin/Universal/Windows/WeChatWin_4.1.13.exe?x=1",
        123,
    ]
    for url in bad:
        caplog.clear()
        assert WechatMirror.from_config(section(url=url)) is None, url
        assert any(r.levelno == logging.WARNING for r in caplog.records), url
    caplog.clear()
    assert WechatMirror.from_config(section(lm="")) is None
    assert any(r.levelno == logging.WARNING for r in caplog.records)

    good = WechatMirror.from_config(section())
    assert good is not None and good.url == URL
    other = "https://dldir1.qq.com/weixin/Universal/Windows/WeChatWin_4.1.13.exe"
    assert WechatMirror.from_config(section(url=other)).url == other


def test_head_request_does_not_follow_redirects():
    made = []

    class FakeResponse:
        status = 302

        def getheaders(self):
            return [("Location", "https://x.qq.com/a.exe"), ("Content-Length", "0")]

    class FakeConnection:
        def __init__(self, host, timeout=None, context=None):
            self.host, self.timeout, self.context, self.closed = host, timeout, context, False
            made.append(self)

        def request(self, method, path, headers=None):
            self.method, self.path = method, path

        def getresponse(self):
            return FakeResponse()

        def close(self):
            self.closed = True

    status, headers = head_request(URL, 5.0, connection=FakeConnection)
    assert (status, headers) == (302, {"location": "https://x.qq.com/a.exe", "content-length": "0"})
    assert len(made) == 1
    conn = made[0]
    assert conn.method == "HEAD" and conn.host == "dldir1v6.qq.com"
    assert conn.path == "/weixin/Universal/Windows/WeChatWin_4.1.13.exe"
    assert conn.timeout == 5.0 and conn.closed


# ---- 终审修正（.superpowers/sdd/2026-11-13-download-offload/final-review.md）----

def test_whole_check_is_capped(monkeypatch):
    """I1：DNS、逐个地址连接、TLS 各有各的超时，加起来会超过 5 秒；整次核对要有上限。"""
    monkeypatch.setattr(download_mirror, "TOTAL_TIMEOUT", 0.2)

    def slow_head(url, timeout):
        time.sleep(1.0)
        return OK

    m = mirror(slow_head)
    start = time.monotonic()
    url, problem = m.check(ITEM)
    assert url is None and "超过" in problem
    assert time.monotonic() - start < 0.8


def test_malformed_length_never_raises_and_is_cached():
    """M1（升为重要）：腾讯回畸形的 Content-Length 也只能退回副本，不能 500，也不能每次都重发 HEAD。"""
    for length in ("¹", "9" * 5000):
        head = FakeHead((200, {"content-length": length, "last-modified": LM}))
        m = mirror(head)
        url, problem = m.check(ITEM)
        assert url is None and len(problem) < 200
        assert m.url_for(ITEM) is None
        assert len(head.calls) == 1


def test_version_mismatch_warns_once_and_explains(caplog):
    """I2：副本换成别的 4.1.x 而配置还写 4.1.13 时，要记警告并说明是配置过时，不是腾讯的问题。"""
    caplog.set_level(logging.WARNING, logger="sph_reply.download_mirror")
    head = FakeHead()
    m = mirror(head)
    url, problem = m.check({**ITEM, "version": "4.1.15"})
    assert url is None
    assert "4.1.15" in problem and "wechat_url" in problem
    assert m.url_for({**ITEM, "version": "4.1.15"}) is None
    assert head.calls == []
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "4.1.15" in warnings[0].getMessage()


def test_head_request_verifies_with_certifi(monkeypatch):
    """I3：项目其他对外 HTTPS 都用 certifi；HEAD 不能依赖服务器的 Windows 证书库。"""
    import certifi
    seen = {}
    real = ssl.create_default_context

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(download_mirror.ssl, "create_default_context", spy)
    made = []

    class Resp:
        status = 200

        def getheaders(self):
            return []

    class Conn:
        def __init__(self, host, timeout=None, context=None):
            self.context = context
            made.append(self)

        def request(self, method, path, headers=None):
            pass

        def getresponse(self):
            return Resp()

        def close(self):
            pass

    head_request(URL, 5.0, connection=Conn)
    assert seen.get("cafile") == certifi.where()
    assert isinstance(made[0].context, ssl.SSLContext)
    assert made[0].context.verify_mode == ssl.CERT_REQUIRED
