"""抖音网页版客户端 check_login：不只看 cookie 在不在，要看页面自己取回的「我是谁」。

登录被平台作废时 cookie 还在，页面却是未登录的样子。判断不了就报 ChannelsError「没能核对」，绝不当成已登录。
"""
from __future__ import annotations

import json

import pytest

from sph_reply.client import AuthExpired, ChannelsError
from sph_reply.platforms import douyin_web as D
from sph_reply.platforms.douyin_web import CaptchaError

from test_douyin_web import HOST, env, resp  # noqa: F401  (env 是 fixture)

SELF = D.IDENTITY_PATHS[0]


def me(uid="7000000000000000001"):
    return {"status_code": 0, "user": {"uid": uid, "nickname": "我的号"}}


def serve(world, *responses, status=200):
    """首页打开时页面自己发出的请求（响应）。"""
    world.home = [{"url": HOST + path + "?aid=6383", "status": status,
                   "text": body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)}
                  for path, body in responses]
    orig = world.capture

    def capture(url, paths):
        if url == D.HOME:
            world.opened.append(url)
            return list(world.home)
        return orig(url, paths)
    world.capture = capture


def test_logged_in_page_with_an_identity_is_fine(env):
    client, world, *_ = env
    serve(world, (SELF, me()))
    client.check_login()                                        # 不抛


@pytest.mark.parametrize("path", D.IDENTITY_PATHS)
def test_every_known_identity_request_counts(env, path):
    client, world, *_ = env
    serve(world, (path, me()))
    client.check_login()


def test_identity_found_in_any_of_the_known_shapes(env):
    client, world, *_ = env
    for body in ({"status_code": 0, "user": {"uid": "1"}}, {"data": {"user_id_str": "1"}}, {"data": {"user_id": 1}},
                 {"status_code": 0, "user": {"sec_uid": "MS4w"}}):
        serve(world, (SELF, body))
        client.check_login()


def test_session_cookie_gone_is_still_auth_expired(env):
    client, world, *_ = env
    world.jar = []
    serve(world, (SELF, me()))
    with pytest.raises(AuthExpired):
        client.check_login()


@pytest.mark.parametrize("status,body", [
    (401, {"status_code": 0}), (200, {"status_code": 8}), (200, {"error_code": 8}), (200, {"data": {"error_code": 8}})])
def test_explicit_logged_out_answers_are_auth_expired_even_with_the_cookie_there(env, status, body):
    """会话被平台作废：cookie 还在，页面自己取的「我是谁」却说没登录。"""
    client, world, *_ = env
    assert world.jar
    serve(world, (SELF, body), status=status)
    with pytest.raises(AuthExpired):
        client.check_login()


@pytest.mark.parametrize("body", [
    {"status_code": 0}, {"status_code": 0, "user": {}}, {"status_code": 0, "user": {"uid": "0"}},
    {"data": {"user_id_str": ""}}, {"status_code": 2, "status_msg": "x"}, "<html>什么都不是</html>", ["a"], {}])
def test_an_answer_we_cannot_read_falls_back_to_cookie_rule_with_warning(env, body, caplog):
    """审查：IDENTITY_PATHS 还没在真页面核对，认不出时照 老规则（cookie 在就算有效）并记警告，不卡住执行者。"""
    client, world, *_ = env
    serve(world, (SELF, body))
    client.check_login()
    assert any("没能核对" in r.getMessage() for r in caplog.records)


def test_no_identity_request_seen_falls_back_to_cookie_rule(env, caplog):
    client, world, *_ = env
    serve(world)                                                # 页面一个「我是谁」的请求都没发（或接口改了名）
    client.check_login()
    assert any("没能核对" in r.getMessage() for r in caplog.records)


def test_a_later_good_answer_wins_over_an_earlier_unreadable_one(env):
    client, world, *_ = env
    serve(world, (SELF, "<html></html>"), (D.IDENTITY_PATHS[1], {"data": {"user_id_str": "1"}}))
    client.check_login()


def test_captcha_is_still_reported_as_captcha(env):
    client, world, *_ = env
    serve(world, (SELF, me()))
    world.captcha["url_hit"] = True
    with pytest.raises(CaptchaError):
        client.check_login()


def test_check_login_only_opens_the_home_page_and_reads_what_the_page_fetched(env):
    client, world, *_ = env
    serve(world, (SELF, me()))
    client.check_login()
    assert world.opened == [D.HOME] and world.actions == []     # 不自己发请求、不点、不滚
