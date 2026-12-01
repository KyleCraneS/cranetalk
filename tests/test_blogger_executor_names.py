"""执行者自动识别博主名字：真的库和 BloggerService，假的抖音客户端。"""
from __future__ import annotations

import pytest

from sph_reply.client import ChannelsError
from sph_reply.blogger_executor import NAME_RETRY
from sph_reply.platforms.douyin_web import CaptchaError
from test_blogger_executor import NOON, Env, cheap_scrypt  # noqa: F401  （cheap_scrypt 是 autouse fixture）


@pytest.fixture
def env():
    e = Env()
    e.client.read_names = []
    e.client.name_error = None
    e.client.nicknames = {}

    def read_nickname(sec_uid):
        e.client.read_names.append(sec_uid)
        if e.client.name_error:
            raise e.client.name_error
        return "某博主"

    e.client.read_nickname = read_nickname
    e.store.update_blogger(e.bid, next_scan_at=NOON + 3600)     # 默认还没到看主页的时间：单独读名字（到了的见最后两条）
    yield e
    e.st.close()


def test_nameless_blogger_gets_its_name_before_any_task(env):
    env.exe.step(env.helper())
    assert env.client.read_names == ["MS4wLjABAAAA"]
    assert env.store.get_blogger(env.bid)["nickname"] == "某博主"


def test_name_is_filled_even_when_auto_comment_is_off(env):
    """添加后不用等打开自动评论就能识别出来。"""
    env.store.update_helper(env.hid, auto_enabled=0)
    env.store.update_blogger(env.bid, next_scan_at=0)          # 关着自动评论不看主页：到点了也照样单独读
    env.exe.step(env.helper())
    assert env.store.get_blogger(env.bid)["nickname"] == "某博主" and env.client.scanned == []


def test_named_blogger_is_not_read_again(env):
    env.store.update_blogger(env.bid, nickname="已有名字")
    env.exe.step(env.helper())
    assert env.client.read_names == []


def test_name_read_failure_retries_after_ten_minutes(env):
    env.client.name_error = ChannelsError("读不到")
    env.exe.step(env.helper())
    assert len(env.client.read_names) == 1 and env.store.get_blogger(env.bid)["nickname"] == ""
    env.now += 60
    env.exe.step(env.helper())
    assert len(env.client.read_names) == 1                     # 10 分钟内不再试
    env.now += NAME_RETRY
    env.client.name_error = None
    env.exe.step(env.helper())
    assert len(env.client.read_names) == 2 and env.store.get_blogger(env.bid)["nickname"] == "某博主"


def test_no_name_read_while_captcha_flagged_or_paused(env):
    for fields in ({"comment_ready": 0}, {"paused_until": NOON + 86400}):
        env.store.update_helper(env.hid, **fields)
        env.exe.step(env.helper())
        assert env.client.read_names == [], fields
        env.store.update_helper(env.hid, comment_ready=-1, paused_until=0)


def test_no_name_read_while_login_is_lost_and_still_failing(env):
    def bad():
        raise ChannelsError("还是失效")

    env.client.check_login = bad
    env.store.update_helper(env.hid, cert_trusted=0)
    env.exe.step(env.helper())
    assert env.client.read_names == []


def test_name_read_hits_captcha_pauses_and_does_nothing_else(env):
    env.client.name_error = CaptchaError()
    env.exe.step(env.helper())
    h = env.helper()
    assert h["comment_ready"] == 0 and int(h["paused_until"]) > env.now and env.client.scanned == []


def test_scan_remembers_the_name_the_page_gave(env):
    env.store.update_blogger(env.bid, next_scan_at=0)
    env.client.name_error = ChannelsError("单独读名字失败了")
    env.client.nicknames = {"MS4wLjABAAAA": "顺手读到的"}          # 读主页时顺手记下的
    env.exe.step(env.helper())
    assert env.store.get_blogger(env.bid)["nickname"] == "顺手读到的"


def test_blogger_due_for_scan_is_not_read_separately_the_scan_reads_the_name(env):
    """刚添加的博主马上就要看主页：不单独开一次主页读名字，看主页时同一次打开顺手读到（新博主名字要等好几分钟）。"""
    env.store.update_blogger(env.bid, next_scan_at=0)
    env.client.nicknames = {"MS4wLjABAAAA": "顺手读到的"}
    env.exe.step(env.helper())
    assert env.client.read_names == [] and env.client.scanned
    assert env.store.get_blogger(env.bid)["nickname"] == "顺手读到的"


def test_failed_name_read_says_why(env):
    said = []
    env.svc.log = lambda level, msg: said.append(msg)
    env.client.name_error = ChannelsError("没读到博主资料")
    env.exe.step(env.helper())
    assert any("ChannelsError：没读到博主资料" in m for m in said), said


def test_due_blogger_still_gets_a_separate_read_if_no_scan_comes_within_the_defer_window(env):
    from sph_reply.blogger_executor import NAME_DEFER
    env.store.update_blogger(env.bid, next_scan_at=0)
    env.store.update_helper(env.hid, scans_today=10**6, scan_day=int(__import__("time").strftime("%Y%m%d", __import__("time").localtime(env.now))))
    env.exe.step(env.helper())
    assert env.client.read_names == []                         # 先等看主页
    env.now += NAME_DEFER
    env.exe.step(env.helper())
    assert env.client.read_names == ["MS4wLjABAAAA"]           # 看主页一直没派出来（今天次数满了）：照样单独读


def test_scan_writes_the_name_through_the_callback_before_the_scan_finishes(env):
    env.store.update_blogger(env.bid, next_scan_at=0)
    seen_mid_scan = []
    env.client.on_nickname = None

    def list_videos(sec_uid, n):
        env.client.on_nickname(sec_uid, "边看边读到的")
        seen_mid_scan.append(env.store.get_blogger(env.bid)["nickname"])
        return [], True

    env.client.list_videos = list_videos
    env.exe.step(env.helper())
    assert seen_mid_scan == ["边看边读到的"]
