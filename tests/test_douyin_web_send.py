"""抖音网页版客户端的发送（send_comment）：假浏览器页面，绝不打开真网站，不连抖音。"""
from __future__ import annotations

import json

import pytest

from sph_reply.browser.cdp import CdpError
from sph_reply.client import AlreadyReplied, ChannelsError, NeedsManualCheck
from sph_reply.platforms import douyin_web as D
from sph_reply.platforms.douyin import NOT_SENT
from sph_reply.platforms.douyin_web import CaptchaError, DouyinWebClient, Selectors
from test_douyin_web import ME, STATE, FakePool, World, comment, resp

PUBLISH = "/aweme/v1/web/comment/publish"          # 抖音页面脚本里的真实路径（没有结尾斜杠）；上线后猜的带斜杠路径让三条评论都记成「结果未确认」
SEL = Selectors(box_js="BOX", editor_js="EDITOR", send_js="SEND", editor_count_js="COUNT", publish_path=PUBLISH)


class SendWorld(World):
    """在读的假页面上加：评论框、输入框、发送按钮。actions 记点击、输入的先后。"""

    def __init__(self):
        super().__init__()
        self.editor_visible = False
        self.typed = ""
        self.editor_count = 1
        self.ready = {"BOX": "ok", "SEND": "ok"}
        self.box_click_ok = True
        self.send_click_result = "ok"        # ok｜gone（点不到）｜noresp（没有响应）｜refused｜bad_text｜no_cid｜error
        self.publish_status = 0
        self.after_press_captcha = False
        self.sent_cid = "c-new"
        self.visible_after = 1               # 发出后第几次回读能在评论列表里看到
        self.reads = 0
        self.pressed = 0
        self.readback_error = False

    def capture(self, url, paths):
        out = super().capture(url, paths)
        if self.pressed:
            self.reads += 1
            if self.readback_error:
                raise CdpError("capture", "断线")
            if self.reads >= self.visible_after:
                body = dict(self.comments)
                body["comments"] = [comment(9, uid=ME)] + body["comments"]
                body["comments"][0]["cid"] = self.sent_cid
                out = [resp(D.COMMENTS, body)] + out[1:]
        return out

    def evaluate(self, expr):
        if "url_hit" in expr:
            hit = self.after_press_captcha and self.pressed
            return {"url_hit": bool(hit), "el_hit": False, "text_hit": False}
        if "'mask'" in expr:                              # ready_js
            for name, state in self.ready.items():
                if name in expr:
                    return state
        if expr == "COUNT":
            return self.editor_count
        if expr.startswith("!!("):                        # present_js
            return self.editor_visible
        if "innerText" in expr:
            return self.typed
        raise AssertionError(f"没想到的求值：{expr[:60]}")

    def click(self, element_js):
        self.actions.append(f"click:{element_js}")
        if element_js == "BOX":
            if self.box_click_ok:
                self.editor_visible = True
            return self.box_click_ok
        return True

    def insert_text(self, text):
        self.actions.append("insert")
        self.typed = text

    def click_capture(self, element_js, paths, wait_seconds=15):
        assert element_js == "SEND" and paths == [PUBLISH]
        if self.send_click_result == "gone":
            return None
        self.actions.append("press")
        self.pressed += 1
        if self.send_click_result == "error":
            raise CdpError("click", "断线")
        if self.send_click_result == "noresp":
            return []
        if self.send_click_result == "refused":
            return [resp(PUBLISH, {"status_code": 2095, "status_msg": "x"})]
        made = {"cid": self.sent_cid, "text": self.typed}
        if self.send_click_result == "bad_text":
            made["text"] = "别的内容"
        if self.send_click_result == "no_cid":
            made = {"text": self.typed}
        return [resp(PUBLISH, {"status_code": self.publish_status, "comment": made})]


@pytest.fixture
def env():
    world = SendWorld()
    pool = FakePool(world)
    from test_douyin_web import FakePage

    class Page(FakePage):
        def click(self, element_js):
            return self.world.click(element_js)

        def insert_text(self, text):
            self.world.insert_text(text)

        def click_capture(self, element_js, paths, wait_seconds=15):
            return self.world.click_capture(element_js, paths, wait_seconds)

    import test_douyin_web
    test_douyin_web.FakePage, old = Page, test_douyin_web.FakePage
    sleeps, clock = [], {"t": 0.0}

    def sleep(s):
        sleeps.append(s)
        clock["t"] += s

    client = DouyinWebClient(pool, sleep=sleep, clock=lambda: clock["t"], rand=lambda a, b: 5.0)
    client.import_session(STATE)
    client.selectors = SEL
    yield client, world, sleeps
    test_douyin_web.FakePage = old


def test_send_refuses_while_selectors_unconfirmed(env):
    client, world, _s = env
    client.selectors = Selectors()                 # 任何一项没确认（None）就拒发
    assert client.selectors.confirmed is False
    assert D.SELECTORS.box_js and D.SELECTORS.editor_js and D.SELECTORS.send_js     # G1 读到的三项都填了
    with pytest.raises(ChannelsError) as e:
        client.send_comment("7500001", "你好")
    assert e.value.code == NOT_SENT and world.opened == []        # 连页面都没开


def test_comment_text_newlines_empty_and_too_long():
    assert DouyinWebClient.comment_text(" 好看\n真的 ") == "好看 真的"
    for bad in ("", "  \n ", "字" * (D.MAX_CHARS + 1)):
        with pytest.raises(ChannelsError) as e:
            DouyinWebClient.comment_text(bad)
        assert e.value.code == NOT_SENT


def test_send_checks_mine_before_typing(env):
    client, world, _s = env
    world.comments["comments"][1] = comment(1, uid=ME)
    with pytest.raises(AlreadyReplied) as e:
        client.send_comment("7500001", "你好")
    assert e.value.code == NOT_SENT and world.actions == []


def test_send_order_and_sent_when_readback_sees_it(env):
    client, world, sleeps = env
    got = client.send_comment("7500001", "写得真好")
    assert got == {"outcome": "sent", "detail": ""}
    assert world.actions == ["click:BOX", "click:EDITOR", "insert", "press"]    # 没有回车、没有 fetch
    assert sleeps and abs(sum(sleeps)) >= 5.0                                   # 第 5 秒才第一次回读


def test_send_unverified_when_readback_never_sees_it(env):
    client, world, _s = env
    world.visible_after = 99
    got = client.send_comment("7500001", "写得真好")
    assert got["outcome"] == "sent_unverified" and got["detail"] == D.UNVERIFIED_TEXT
    assert world.reads == 3                                                    # 第 5、15、25 秒各一次


def test_readback_errors_do_not_turn_into_failure_or_resend(env):
    client, world, _s = env
    world.readback_error = True
    got = client.send_comment("7500001", "写得真好")
    assert got["outcome"] == "sent_unverified" and world.pressed == 1


@pytest.mark.parametrize("state,why", [("BOX", "no_box"), ("EDITOR", "no_editor"), ("COUNT", "many"),
                                       ("SEND", "not_ready"), ("TYPED", "mismatch")])
def test_failures_before_press_are_not_sent(env, state, why):
    client, world, _s = env
    if why == "no_box":
        world.box_click_ok = False
    elif why == "no_editor":
        world.box_click_ok = True
        world.click = lambda js: (world.actions.append(f"click:{js}") or True) if js != "BOX" else True
    elif why == "many":
        world.editor_count = 2
    elif why == "not_ready":
        world.ready["SEND"] = "blocked"
    elif why == "mismatch":
        world.insert_text = lambda text: setattr(world, "typed", "被改过的字")
    with pytest.raises(ChannelsError) as e:
        client.send_comment("7500001", "写得真好")
    assert e.value.code == NOT_SENT and world.pressed == 0


def test_send_button_not_clickable_is_not_sent(env):
    client, world, _s = env
    world.send_click_result = "gone"
    with pytest.raises(ChannelsError) as e:
        client.send_comment("7500001", "你好")
    assert e.value.code == NOT_SENT and world.pressed == 0


def test_error_after_press_is_needs_manual_check_and_never_retried(env):
    client, world, _s = env
    world.send_click_result = "error"
    with pytest.raises(NeedsManualCheck):
        client.send_comment("7500001", "你好")
    assert world.pressed == 1


def test_no_publish_response_is_needs_manual_check(env):
    client, world, _s = env
    world.send_click_result = "noresp"
    with pytest.raises(NeedsManualCheck):
        client.send_comment("7500001", "你好")
    assert world.pressed == 1


@pytest.mark.parametrize("result", ["bad_text", "no_cid"])
def test_odd_success_response_is_needs_manual_check(env, result):
    client, world, _s = env
    world.send_click_result = result
    with pytest.raises(NeedsManualCheck):
        client.send_comment("7500001", "你好")


def test_platform_refusal_carries_its_code(env):
    client, world, _s = env
    world.send_click_result = "refused"
    with pytest.raises(ChannelsError) as e:
        client.send_comment("7500001", "你好")
    assert e.value.code == 2095 and not isinstance(e.value, NeedsManualCheck)


def test_captcha_after_press_is_risk_not_retry(env):
    client, world, _s = env
    world.after_press_captcha = True
    with pytest.raises(CaptchaError):
        client.send_comment("7500001", "你好")
    assert world.pressed == 1


def test_no_second_press_in_one_call(env):
    client, world, _s = env
    world.visible_after = 99
    client.send_comment("7500001", "你好")
    assert world.actions.count("press") == 1
    assert json.dumps(world.actions).count("fetch") == 0


def test_the_built_in_publish_path_is_the_one_the_douyin_page_scripts_use():
    from sph_reply.platforms.douyin_web import SELECTORS
    assert SELECTORS.publish_path == "/aweme/v1/web/comment/publish"
