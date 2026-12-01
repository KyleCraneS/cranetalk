"""在网页里人工过滑块——看服务器浏览器画面、把使用者自己的拖动原样转发、验证没了才恢复。程序自己从不拖。"""
from contextlib import contextmanager
from pathlib import Path

import pytest

from sph_reply import captcha_desk as CD
from sph_reply.captcha_desk import CaptchaDesk, DeskError, check_points, in_bounds
from sph_reply.client import BrowserBusyError
from sph_reply.platforms.human_check import evidence_of
from test_captcha_proof import ShotPage, server_helper
from test_web_bloggers import H, World  # noqa: F401

URL = "https://www.douyin.com/user/MS4x?from=secret"


class FakePage:
    def __init__(self, url=URL, captcha=True, width=1280, height=720):
        self._url, self.captcha, self.size = url, captcha, (width, height)
        self.paths, self.gotos = [], []

    def url(self):
        return self._url

    def goto(self, url, wait_seconds=0):
        self.gotos.append(url)
        self._url = url

    def screenshot(self, clip=None, fmt="png", quality=None):
        assert fmt == "jpeg"
        return b"\xff\xd8jpg"

    def viewport(self):
        return {"width": self.size[0], "height": self.size[1]}

    def mouse_path(self, points):
        self.paths.append(points)
        return len(points)


class FakeClient:
    def __init__(self, page=None, busy=False):
        self.page, self.busy, self.opened = page or FakePage(), busy, 0

    @contextmanager
    def human_page(self):
        if self.busy:
            raise BrowserBusyError("忙")
        self.opened += 1
        yield self.page

    @staticmethod
    def captcha_visible(page):
        return page.captcha


class FakeService:
    def __init__(self, url=URL, where="www.douyin.com/user/MS4x", at=100):
        self.captcha_proof = {7: {"at": at, "hit": "x", "where": where, "shot": b"", "url": url}}
        self.logs, self.resumed = [], []

    def _safe_log(self, level, msg):
        self.logs.append(msg)

    def reset_server_state(self, hid):
        self.resumed.append(hid)


HELPER = {"id": 7, "comment_ready": 0}


def desk_of(svc=None):
    clock = [1000.0]
    d = CaptchaDesk(svc or FakeService(), clock=lambda: clock[0], sleep=lambda s: None)
    return d, clock


def test_check_points_rejects_bad_tracks():
    ok = check_points([{"x": 1, "y": 2, "t": 0}, {"x": 3, "y": 4, "t": 10}])
    assert ok == [{"x": 1.0, "y": 2.0, "t": 0.0}, {"x": 3.0, "y": 4.0, "t": 10.0}]
    assert check_points([{"x": 1, "y": 2}]) == [{"x": 1.0, "y": 2.0, "t": 0.0}]
    bad = [[], "x", [{"x": 1}], [{"x": True, "y": 1, "t": 0}], [{"x": float("nan"), "y": 1, "t": 0}],
           [{"x": 1, "y": 1, "t": 10}, {"x": 1, "y": 1, "t": 5}],                 # 时间倒着走
           [{"x": 1, "y": 1, "t": 0}, {"x": 1, "y": 1, "t": CD.SPAN_MAX_MS + 1}],  # 太长
           [{"x": 1, "y": 1, "t": i} for i in range(CD.POINTS_MAX + 1)]]           # 太多
    for b in bad:
        with pytest.raises(DeskError) as e:
            check_points(b)
        assert e.value.status == 400
    assert in_bounds(ok, 10, 10) and not in_bounds(ok, 2, 10) and not in_bounds(ok, 0, 0)


def test_live_returns_jpeg_size_and_captcha_without_touching_page():
    d, _ = desk_of()
    c = FakeClient()
    got = d.live(HELPER, c)
    assert got["image"].startswith("data:image/jpeg;base64,") and got["width"] == 1280 and got["height"] == 720
    assert got["captcha"] is True and got["reopened"] is False
    assert c.page.paths == [] and c.page.gotos == []                       # 只看，不点不动


def test_live_reopens_remembered_url_when_browser_was_reaped():
    d, _ = desk_of()
    c = FakeClient(FakePage(url="about:blank"))
    assert d.live(HELPER, c)["reopened"] is True and c.page.gotos == [URL]
    c.page._url = "about:blank"                                            # 中途又被回收：照样重开
    assert d.live(HELPER, c)["reopened"] is True


def test_reopen_once_when_first_seen_on_another_page_then_leave_it():
    d, _ = desk_of()
    c = FakeClient(FakePage(url="https://member.bilibili.com/platform/home"))
    assert d.live(HELPER, c)["reopened"] is True and c.page.gotos == [URL]
    c.page._url = "https://www.douyin.com/user/MS4x/after"                 # 过了验证平台自己跳走：不再拉回去
    assert d.live(HELPER, c)["reopened"] is False and c.page.gotos == [URL]


def test_no_remembered_url_never_navigates():
    d, _ = desk_of(FakeService(url=""))
    c = FakeClient(FakePage(url="about:blank"))
    assert d.live(HELPER, c)["reopened"] is False and c.page.gotos == []


def test_drag_forwards_users_track_checks_bounds_and_rate():
    svc = FakeService()
    d, clock = desk_of(svc)
    c = FakeClient()
    pts = [{"x": 10, "y": 300, "t": 0}, {"x": 200, "y": 302, "t": 400}]
    got = d.drag(HELPER, c, pts)
    assert c.page.paths == [[{"x": 10.0, "y": 300.0, "t": 0.0}, {"x": 200.0, "y": 302.0, "t": 400.0}]]
    assert got["captcha"] is True and svc.logs == ["执行者 7 人工处理验证：拖动一次（验证还在）"]
    with pytest.raises(DeskError) as e:                                   # 1 秒内再拖
        d.drag(HELPER, c, pts)
    assert e.value.status == 429
    clock[0] += 1.1
    with pytest.raises(DeskError) as e:                                   # 超出画面
        d.drag(HELPER, c, [{"x": 2000, "y": 1, "t": 0}])
    assert e.value.status == 400 and len(c.page.paths) == 1
    clock[0] += 1.1
    c.page.captcha = False
    d.drag(HELPER, c, [{"x": 5, "y": 5, "t": 0}])
    assert svc.logs[-1] == "执行者 7 人工处理验证：点了一次（验证不见了）"
    assert all("secret" not in m for m in svc.logs)


def test_done_resumes_only_when_captcha_gone():
    svc = FakeService()
    d, _ = desk_of(svc)
    c = FakeClient()
    with pytest.raises(DeskError) as e:
        d.done(HELPER, c)
    assert e.value.status == 409 and str(e.value) == CD.STILL_THERE and svc.resumed == []
    c.page.captcha = False
    assert d.done(HELPER, c) == {"ok": True} and svc.resumed == [7]


def test_refuses_when_not_paused_no_client_or_busy():
    d, _ = desk_of()
    for helper, client, msg in (({"id": 7, "comment_ready": 1}, FakeClient(), CD.NOT_PAUSED),
                                ({"id": 7, "comment_ready": -1}, FakeClient(), CD.NOT_PAUSED),
                                (HELPER, None, CD.NO_BROWSER),
                                (HELPER, FakeClient(busy=True), CD.BUSY)):
        with pytest.raises(DeskError) as e:
            d.live(helper, client)
        assert e.value.status == 409 and str(e.value) == msg


def test_evidence_remembers_full_url():
    assert evidence_of(ShotPage(), "x")["url"] == "https://www.douyin.com/user/MS4x?from=secret&x=1"


# ---- 网页接口

@pytest.fixture
def w(tmp_path):
    world = World(tmp_path)
    yield world
    world.manager.stop()
    world.storage.close()


class StubExec:
    def __init__(self, client):
        self.client = client

    def client_for(self, helper):
        return self.client


def test_endpoints_owner_admin_only_and_resume(w):
    alice, bob, boss = w.client("alice"), w.client("bob"), w.client("boss")
    hid = server_helper(w, alice)
    client = FakeClient()
    w.app.state.blogger_executor = StubExec(client)
    assert alice.get(f"/api/helpers/{hid}/captcha-live").status_code == 409     # 没被验证拦住
    w.service.keep_captcha_proof(hid, {"hit": "a", "where": "www.douyin.com/user/MS4x", "shot": b"", "url": URL})
    w.service.set_server_state(hid, captcha=False)
    assert "secret" not in str(w.service.captcha_proof_view(hid))
    r = alice.get(f"/api/helpers/{hid}/captcha-live")
    assert r.status_code == 200 and r.json()["captcha"] is True and r.headers["cache-control"] == "no-store"
    assert boss.get(f"/api/helpers/{hid}/captcha-live").status_code == 200
    assert bob.get(f"/api/helpers/{hid}/captcha-live").status_code == 404
    assert bob.post(f"/api/helpers/{hid}/captcha-drag", json={"points": [{"x": 1, "y": 1, "t": 0}]},
                    headers=H).status_code == 404
    r = alice.post(f"/api/helpers/{hid}/captcha-drag", json={"points": [{"x": 1, "y": 1, "t": 0}]}, headers=H)
    assert r.status_code == 200 and client.page.paths
    assert alice.post(f"/api/helpers/{hid}/captcha-drag", json={"points": "x"}, headers=H).status_code in (400, 422)
    assert alice.post(f"/api/helpers/{hid}/captcha-done", headers=H).status_code == 409
    client.page.captcha = False
    assert bob.post(f"/api/helpers/{hid}/captcha-done", headers=H).status_code == 404
    assert alice.post(f"/api/helpers/{hid}/captcha-done", headers=H).json() == {"ok": True}
    h = w.service.store.get_helper(hid)
    assert int(h["comment_ready"]) == -1 and w.service.captcha_proof_view(hid) is None


def test_page_has_handle_button_and_live_modal():
    pages = (Path(__file__).resolve().parent.parent / "sph_reply" / "webui" / "pages.js").read_text(encoding="utf-8")
    assert "btn('去处理'" in pages and "/captcha-live" in pages and "/captcha-drag" in pages and "/captcha-done" in pages
    assert "pointerdown" in pages and "isConnected" in pages


def test_drag_not_replayed_when_page_reopened_or_changed():
    """审查发现：浏览器中途被回收重开、或已经换了一页，轨迹是按旧画面画的，不能回放。"""
    d, clock = desk_of()
    c = FakeClient(FakePage(url="about:blank"))
    got = d.drag(HELPER, c, [{"x": 5, "y": 5, "t": 0}], "www.douyin.com/user/ms4x")
    assert got["moved"] is True and got["reopened"] is True and c.page.paths == []
    clock[0] += 1.1
    got = d.drag(HELPER, c, [{"x": 5, "y": 5, "t": 0}], "member.bilibili.com/platform/home")
    assert got["moved"] is True and c.page.paths == []
    clock[0] += 1.1
    got = d.drag(HELPER, c, [{"x": 5, "y": 5, "t": 0}], got["page"])        # 对上了才回放
    assert got["moved"] is False and len(c.page.paths) == 1


def test_done_refuses_right_after_reopen():
    svc = FakeService()
    d, _ = desk_of(svc)
    c = FakeClient(FakePage(url="about:blank", captcha=False))               # 刚重开，滑块可能还没画出来
    with pytest.raises(DeskError) as e:
        d.done(HELPER, c)
    assert str(e.value) == CD.REOPENED and svc.resumed == []
    assert d.done(HELPER, c) == {"ok": True} and svc.resumed == [7]


def test_huge_int_coordinate_is_400_not_500():
    with pytest.raises(DeskError) as e:
        check_points([{"x": 10 ** 400, "y": 1, "t": 0}])
    assert e.value.status == 400


def test_bilibili_human_page_stays_on_current_page():
    from sph_reply.platforms.bilibili_blogger import BilibiliBloggerClient

    class Inner:
        stays = []

        @contextmanager
        def _browser(self, *, sending=False, stay=False):
            self.stays.append(stay)

            class T:
                page = "P"
            yield T()

    inner = Inner()
    with BilibiliBloggerClient(inner).human_page() as page:
        assert page == "P"
    assert inner.stays == [True]
