"""快手评论博主真发——点评论框、输入、核对、点「发送」、按结构认结果、回读；点了「发送」之后绝不重发。"""
import json

import pytest

from sph_reply.client import AlreadyReplied, ChannelsError, NeedsManualCheck, RiskControl
from sph_reply.platforms import kuaishou_blogger as KB
from sph_reply.platforms.douyin import NOT_SENT
from sph_reply.platforms.human_check import CaptchaError
from sph_reply.platforms.kuaishou import ready_js
from test_kuaishou_blogger import FakePage, Rig, hit

TEXT = "写得真好"
ME = "3xme"                          # 这个号在快手的公开 id（评论里的 authorId）


def comments(*rows):
    return {"data": {"visionCommentList": {"commentCount": len(rows), "pcursor": "no_more", "rootComments": [
        {"commentId": cid, "authorId": author, "authorName": "某人", "content": text} for cid, author, text in rows]}}}


class SendPage(FakePage):
    """评论框、发送按钮、点发送后的响应、之后回读看到的评论区都由 world 决定。"""

    def click(self, element_js):
        w = self.world
        w.clicks.append(element_js)
        if element_js == KB.BOX_JS and w.box_count == 1:
            w.focused = True
            return True
        return False

    def insert_text(self, text):
        assert self.world.focused, "没点评论框就输入"
        self.world.typed += self.world.mangle(text)

    def click_capture(self, element_js, paths, wait_seconds=15, settle=0.0):
        w = self.world
        assert element_js == KB.SEND_JS and paths == KB.PUBLISH_PATHS
        if w.send_gone:
            return None
        w.pressed += 1
        w.log = w.log + w.new_apis
        w.first = w.after                                    # 之后打开作品页看到的评论区
        return w.publish

    def evaluate(self, expr, await_promise=False):
        w = self.world
        if expr == KB.BOX_COUNT_JS:
            return w.box_count
        if expr == KB.BOX_VALUE_JS:
            return w.typed
        if expr == KB.SEND_READY_JS:
            return bool(w.typed) and w.ready
        if expr == KB.ALL_APIS_JS:
            return {"n": len(w.log), "tail": w.log[-30:]}
        if expr in (ready_js(KB.BOX_JS), ready_js(KB.SEND_JS)):
            return w.ready_state
        if expr == KB.CAPTCHA_JS and w.captcha_after_press and w.pressed:
            return True
        return super().evaluate(expr, await_promise)


@pytest.fixture
def rig(monkeypatch):
    monkeypatch.setattr("test_kuaishou_blogger.FakePage", SendPage)
    r = Rig()
    import test_kuaishou_blogger as T

    def sleep(sec):                                   # 停一下时钟也往前走（否则「等按钮可点」会一直等）
        r.sleeps.append(sec)
        r.now[0] += sec
    r.client._sleep = r.client.inner._sleep = sleep
    w = r.world
    w.clicks, w.typed, w.focused, w.pressed = [], "", False, 0
    w.box_count, w.ready, w.send_gone, w.captcha_after_press = 1, True, False, False
    w.ready_state = "ok"
    w.log = ["/graphql", "/graphql", "/rest/v/user/x"]               # 打开作品页时调过的
    w.mangle = lambda t: t
    w.new_apis = ["/graphql"]
    w.first = [hit(comments(("c1", "999", "别人写的")))]
    w.after = [hit(comments(("c1", "999", "别人写的"), ("c9", ME, TEXT)))]
    w.publish = [hit({"data": {"visionAddComment": {"commentId": "c9", "content": TEXT, "result": 1}}}, "visionAddComment")]
    assert T.FakePage is SendPage
    return r


def test_sends_and_confirms_on_readback_and_learns_public_id(rig):
    assert rig.client.public_id == ""
    got = rig.client.send_comment("3xv", TEXT)
    assert got == {"outcome": "sent", "detail": "", "note": "点发送后页面新调的接口：/graphql、visionAddComment"}
    w = rig.world
    assert w.pressed == 1 and w.typed == TEXT and w.clicks == [KB.BOX_JS]
    assert sum(rig.sleeps) >= KB.READBACK_TIMES[0]                              # 等到第一个回读时间点
    assert rig.client.public_id == ME                                            # 认出自己的评论，记下公开 id


def test_already_commented_by_public_id_or_same_text_not_sent(rig):
    rig.world.first = [hit(comments(("c6", "3xother", TEXT)))]                  # 上次可能已经发出去了
    with pytest.raises(AlreadyReplied) as e:
        rig.client.send_comment("3xv", TEXT)
    assert e.value.code == NOT_SENT and rig.world.pressed == 0 and rig.world.typed == ""
    rig.world.first = [hit(comments(("c5", ME, "以前写的别的")))]
    assert rig.client.send_comment("3xv", TEXT)["outcome"] == "sent"            # 还不知道公开 id：只能按字比
    rig.world.first = [hit(comments(("c5", ME, "以前写的别的")))]
    with pytest.raises(AlreadyReplied):                                          # 学到公开 id 之后能认出来
        rig.client.send_comment("3xw", "另一句话")
    assert rig.world.pressed == 1


def test_no_comment_list_is_not_sent(rig):
    rig.world.first = [hit({"data": {"visionVideoDetail": {"photo": {"id": "3xv"}}}}, "visionVideoDetail")]
    with pytest.raises(ChannelsError) as e:
        rig.client.send_comment("3xv", TEXT)
    assert e.value.code == NOT_SENT and str(e.value).startswith(KB.NO_LIST_TEXT) and rig.world.pressed == 0
    rig.world.first = [hit(comments())]                                          # 评论区是空的：可以发
    rig.world.after = [hit(comments(("c9", ME, TEXT)))]
    assert rig.client.send_comment("3xv", TEXT)["outcome"] == "sent"


@pytest.mark.parametrize("setup,msg", [
    (lambda w: setattr(w, "box_count", 0), KB.NO_BOX_TEXT),
    (lambda w: setattr(w, "box_count", 2), KB.NO_BOX_TEXT),
    (lambda w: setattr(w, "mangle", lambda t: t[:-1]), KB.MISMATCH_TEXT),
    (lambda w: setattr(w, "ready", False), KB.SEND_NOT_READY_TEXT),
    (lambda w: setattr(w, "send_gone", True), KB.SEND_GONE_TEXT),
    (lambda w: setattr(w, "ready_state", "blocked"), KB.NO_BOX_TEXT),            # 被问卷卡片之类挡住
])
def test_problems_before_press_are_not_sent(rig, setup, msg):
    setup(rig.world)
    with pytest.raises(ChannelsError) as e:
        rig.client.send_comment("3xv", TEXT)
    assert type(e.value) is ChannelsError and e.value.code == NOT_SENT and str(e.value) == msg
    assert rig.world.pressed == 0


def test_bad_text_rejected_before_opening(rig):
    for bad, msg in (("  \n ", KB.EMPTY_TEXT), ("字" * (KB.MAX_CHARS + 1), KB.TOO_LONG_TEXT)):
        with pytest.raises(ChannelsError) as e:
            rig.client.send_comment("3xv", bad)
        assert str(e.value) == msg and e.value.code == NOT_SENT
    assert rig.world.captured == []
    assert KB.KuaishouBloggerClient.comment_text("第一行\n第二行 ") == "第一行 第二行"


def test_recognised_but_not_seen_on_readback_is_sent_unverified(rig):
    rig.world.after = [hit(comments(("c1", "999", "别人写的")))]
    got = rig.client.send_comment("3xv", TEXT)
    assert got["outcome"] == "sent_unverified" and got["detail"] == KB.UNVERIFIED_TEXT
    assert got["note"].startswith("点发送后页面新调的接口：") and TEXT not in got["note"]
    assert rig.world.pressed == 1


def test_unrecognised_response_but_seen_on_readback_is_sent(rig):
    rig.world.publish = []                                                        # 接口不在名单里：什么都没收到
    rig.world.new_apis = ["/rest/v/photo/comment/publish"]
    assert rig.client.send_comment("3xv", TEXT)["outcome"] == "sent"


def test_nothing_recognised_nothing_seen_is_unconfirmed_with_new_paths(rig):
    rig.world.publish = []
    rig.world.new_apis = ["/graphql", "/rest/v/photo/comment/publish"]           # GraphQL 打开页面时调过也要算新的
    rig.world.after = [hit(comments(("c1", "999", "别人写的")))]
    with pytest.raises(NeedsManualCheck) as e:
        rig.client.send_comment("3xv", TEXT)
    text = str(e.value)
    assert text.startswith(KB.NO_RESPONSE_TEXT) and "/graphql、/rest/v/photo/comment/publish" in text
    assert TEXT not in text and rig.world.pressed == 1


def test_explicit_refusal_from_comment_add(rig):
    rig.world.publish = [hit({"errors": [{"message": "评论太频繁"}]}, "visionAddComment")]
    with pytest.raises(ChannelsError) as e:
        rig.client.send_comment("3xv", TEXT)
    assert type(e.value) is ChannelsError and str(e.value) == KB.REFUSED_TEXT % "评论太频繁"
    assert e.value.code == -1                                                     # 不是 NOT_SENT：拒收要人看


def test_other_graphql_errors_are_not_refusal(rig):
    """别的接口出错不能当成拒收（否则可能已经发出去的评论被当失败、再发一次）。"""
    rig.world.publish = [hit({"errors": [{"message": "x"}]}, "visionVideoDetail")]
    rig.world.after = [hit(comments(("c1", "999", "别人写的")))]
    with pytest.raises(NeedsManualCheck):
        rig.client.send_comment("3xv", TEXT)


def test_captcha_after_press_stops(rig):
    rig.world.captcha_after_press = True
    with pytest.raises(CaptchaError):
        rig.client.send_comment("3xv", TEXT)
    assert rig.world.pressed == 1


def test_published_recognises_by_structure():
    rows = [("photo/comment/add", 200, {"result": 1, "data": {"comment": {"commentId": "c1", "content": "好 看"}}})]
    assert KB.published(rows, "好\xa0看") == ("c1", "")
    assert KB.published([("photo/comment/add", 200, {"result": 2, "error_msg": "太频繁"})], "x") == ("", "太频繁")
    assert KB.published([("visionVideoDetail", 200, {"result": 2})], "x") == ("", "")       # 别的接口
    assert KB.published([("visionAddComment", 200, json.loads('{"data": null}'))], "x") == ("", "")


@pytest.mark.parametrize("row", [
    ("photo/comment/add", 502, {"result": 2}),                  # 5xx：不管正文写什么都是结果不明
    ("photo/comment/add", 200, {"result": 109}),                # 点了之后才登录失效：结果不明
    ("photo/comment/add", 200, {"result": 110}),
    ("photo/comment/add", 200, {"result": "2"}),                # 看不懂
    ("photo/comment/add", 200, {"result": True}),
    ("visionAddComment", 200, {"errors": [{"message": "x"}], "data": {"visionAddComment": {"result": 1}}}),  # 有数据
])
def test_unclear_responses_are_not_refusals(row):
    assert KB.published([row], "稿子") == ("", "")


def test_abnormal_account_is_risk_not_failure(rig):
    """快手回 119120（号状态异常）：同老功能当风控（执行者暂停 24 小时、算可能已发出），不当普通失败。"""
    assert KB.published([("photo/comment/add", 200, {"result": 119120})], "x") == ("", KB.ABNORMAL)
    assert KB.published([("photo/comment/add", 502, {"result": 119120})], "x") == ("", "")
    rig.world.publish = [hit({"result": 119120}, path="/rest/v/photo/comment/add")]
    with pytest.raises(RiskControl) as e:
        rig.client.send_comment("3xv", TEXT)
    assert e.value.code == 119120 and rig.world.pressed == 1
