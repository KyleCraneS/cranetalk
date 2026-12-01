import io
import json
import urllib.error
import urllib.request

import pytest

from sph_helper.platform import PlatformClient, PlatformError, Unauthorized


class FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeOpener:
    def __init__(self, reply=None, error=None) -> None:
        self.reply, self.error, self.calls = reply or {}, error, []

    def open(self, req, timeout=None):
        self.calls.append((req, timeout))
        if self.error is not None:
            raise self.error
        return FakeResponse(json.dumps(self.reply).encode("utf-8"))


def test_bearer_and_no_proxy(monkeypatch):
    opener = FakeOpener({"ok": True})
    client = PlatformClient("http://1.2.3.4:9021/", "sphh_abc", opener=opener)
    assert client.next() == {"ok": True}
    req, timeout = opener.calls[0]
    assert req.full_url == "http://1.2.3.4:9021/api/helper/next"
    assert req.get_header("Authorization") == "Bearer sphh_abc"
    assert timeout == 20
    # 默认 opener 不走系统代理
    # （空的 ProxyHandler 会被 build_opener 丢掉，所以结果是：不存在任何代理处理器）
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    real = PlatformClient("http://x", "t").opener
    assert not [h for h in real.handlers if isinstance(h, urllib.request.ProxyHandler)]


def test_pair_sends_no_authorization_and_body():
    opener = FakeOpener({"helper_id": 3, "token": "sphh_x"})
    out = PlatformClient("http://s", None, opener=opener).pair("ABCD2345", "我的电脑", "0.1.0")
    req, _ = opener.calls[0]
    assert out["helper_id"] == 3
    assert req.get_header("Authorization") is None
    assert json.loads(req.data.decode("utf-8")) == {"code": "ABCD2345", "device_name": "我的电脑", "version": "0.1.0"}


def _http_error(code: int, payload: dict) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://s/x", code, "err", {}, io.BytesIO(json.dumps(payload).encode("utf-8")))


def test_401_raises_unauthorized():
    client = PlatformClient("http://s", "t", opener=FakeOpener(error=_http_error(401, {"error": "小助手需要重新配对"})))
    with pytest.raises(Unauthorized):
        client.next()


def test_other_failures_raise_platform_error():
    with pytest.raises(PlatformError) as e1:
        PlatformClient("http://s", "t", opener=FakeOpener(error=_http_error(400, {"error": "配对码不对"}))).next()
    assert "配对码不对" in str(e1.value) and not isinstance(e1.value, Unauthorized)
    with pytest.raises(PlatformError):
        PlatformClient("http://s", "t", opener=FakeOpener(error=urllib.error.URLError("拒绝连接"))).next()
    with pytest.raises(PlatformError):
        PlatformClient("http://s", "t", opener=FakeOpener(error=TimeoutError("超时"))).next()


def test_report_bodies():
    opener = FakeOpener({"ok": True})
    c = PlatformClient("http://s", "t", opener=opener)
    c.report_comment(5, "sent", "ok")
    c.report_search("sid", [{"username": "u", "nickname": "n"}], "")
    c.report_scan(blogger_id=2, ok=True, videos=[], error="", risk=False)
    bodies = [(r.full_url.rsplit("/", 1)[1], json.loads(r.data.decode("utf-8"))) for r, _ in opener.calls]
    assert bodies[0] == ("comment", {"comment_id": 5, "outcome": "sent", "detail": "ok"})
    assert bodies[1] == ("search", {"search_id": "sid", "accounts": [{"username": "u", "nickname": "n"}], "error": ""})
    assert bodies[2][0] == "scan" and bodies[2][1]["blogger_id"] == 2


def test_next_declares_material_cap():
    opener = FakeOpener({"kind": "idle", "wait": 30})
    assert PlatformClient("http://s", "t", opener=opener).next() == {"kind": "idle", "wait": 30}
    req, _ = opener.calls[0]
    assert req.full_url == "http://s/api/helper/next"
    assert json.loads(req.data.decode("utf-8")) == {"caps": ["material"]}   # 旧平台不认这个体，照常回任务


def test_report_material_posts_body_with_long_timeout():
    opener = FakeOpener({"ok": True})
    body = {"video_id": 3, "ok": True, "kind": "video", "frames": ["/9j/"], "audio": "", "audio_format": "",
            "duration": 20, "comments": [{"content": "好", "like_count": 1}], "music": "", "used": ["frames", "comments"],
            "note": ""}
    assert PlatformClient("http://s", "t", opener=opener).report_material(**body) == {"ok": True}
    req, timeout = opener.calls[0]
    assert req.full_url == "http://s/api/helper/material" and req.get_header("Authorization") == "Bearer t"
    assert json.loads(req.data.decode("utf-8")) == body
    assert timeout >= 60                                   # 素材最多约 11 MB，20 秒的默认超时不够


@pytest.mark.parametrize("code", [404, 409, 413])
def test_report_material_errors_carry_status(code):
    client = PlatformClient("http://s", "t", opener=FakeOpener(error=_http_error(code, {"error": "不收"})))
    with pytest.raises(PlatformError) as e:
        client.report_material(video_id=1, ok=False)
    assert e.value.status == code
