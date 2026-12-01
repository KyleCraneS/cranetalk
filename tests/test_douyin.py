"""抖音客户端（sph_reply/platforms/douyin.py）。

全部用假的 HTTP 会话和假的浏览器页面，绝不联网、不碰 data/probe 里保存的真会话。
样本来自 tests/fixtures/platforms/douyin-*.json（真实响应去敏后的）。
"""
from __future__ import annotations

import calendar
import copy
import json
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
import requests

from sph_reply import service
from sph_reply.browser.cdp import CdpError
from sph_reply.client import AuthExpired, ChannelsError, NeedsManualCheck, RiskControl
from sph_reply.config import load_config
from sph_reply.platforms import douyin as D
from sph_reply.platforms.douyin import DouyinClient, map_comment, map_post
from sph_reply.store import Store

FIX = Path(__file__).resolve().parent / "fixtures" / "platforms"
NOON = int(time.mktime((2026, 11, 11, 12, 0, 0, 0, 0, -1)))
ITEM = "@item/AAAA+BBBB==" + "x" * 20
CID1 = "@cmt/one=="
CID2 = "@cmt/two=="
STATE = {"cookies": [{"name": "sessionid", "value": "s3cret", "domain": ".douyin.com", "path": "/"}],
         "profile": "acct-douyin-test", "uid": "UID-SELF", "nickname": "我的号"}


def sample(name):
    return json.loads((FIX / f"douyin-{name}.json").read_text(encoding="utf-8"))["requests"][0]["body"]


# ---------------------------------------------------------------- 假的世界：假 HTTP + 假 Page

class Resp:
    def __init__(self, text="", status=200, headers=None):
        self.status_code, self.text, self.headers = status, text, headers or {}

    @staticmethod
    def js(obj, status=200):
        return Resp(json.dumps(obj, ensure_ascii=False), status)


class FakeHttp(requests.Session):
    """不联网：get 按 handler(path, params) 回答。"""

    def __init__(self, handler):
        super().__init__()
        self.handler, self.calls = handler, []

    def get(self, url, params=None, headers=None, timeout=None, allow_redirects=True, **kw):
        assert allow_redirects is False
        assert url.startswith("https://creator.douyin.com/")
        self.calls.append((url, dict(params or {}), dict(headers or {})))
        out = self.handler(url.split("douyin.com", 1)[1], dict(params or {}))
        if isinstance(out, Exception):
            raise out
        return out


class FakePage:
    def __init__(self, handler, location="about:blank", jar=None):
        self.handler, self.location, self.gotos, self.fetches = handler, location, [], []
        self.jar = jar if jar is not None else []        # 浏览器手上的 cookie（Storage.getCookies 的样子）

    def cookies(self):
        return copy.deepcopy(self.jar)

    def url(self):
        return self.location

    def goto(self, url, wait_seconds=6):
        self.gotos.append(url)
        self.location = url

    def fetch(self, url, method="GET", body=None, headers=None):
        self.fetches.append({"url": url, "method": method, "body": body, "headers": headers})
        out = self.handler(url, method, body)
        if isinstance(out, Exception):
            raise out
        return out


class FakePool:
    def __init__(self, handler, root=Path("C:/nonexistent-profiles")):
        self.handler, self.profile_root, self.keys, self.page_obj = handler, root, [], None
        self.cookie_args = []                       # 每次开页面时传进来的 cookies
        self.jar = []                               # 浏览器手上的 cookie
        self.closed = []                            # 叫过 close 的 key

    @contextmanager
    def page(self, key, profile, cookies=None):
        self.keys.append((key, Path(profile).name, bool(cookies)))
        self.cookie_args.append(copy.deepcopy(cookies))
        self.page_obj = FakePage(self.handler, jar=self.jar)
        yield self.page_obj

    def close(self, key):
        self.closed.append(key)


class World:
    """一个作品、两条顶层评论的假抖音。reply_mode 决定回复接口怎么回答。"""

    def __init__(self):
        self.reply_mode = "ok"          # ok／empty／verify／login／ignored（回 0 但不记）／error
        self.replies = []
        self.reads_fail = False
        # 楼中楼：comment_id → 原始回复列表；没放的评论回 status_code 4（实测的样子）
        self.sub = {}
        self.sub_calls = []
        # 作品数据（item/mget）：item_id_plain → metrics（抖音给的是字符串数字）；metrics_mode：ok／error／login／verify
        self.metrics = {"7000000000000000001": {"view_count": "37", "like_count": "5", "favorite_count": "2",
                                                "share_count": "1", "comment_count": "2", "like_rate": "0.135135"}}
        self.metrics_mode = "ok"
        self.metrics_calls = []
        # 作品管理列表（janus work_list）：aweme_id → statistics（数字）；默认空＝列表里没有这个作品，用 mget 的数。
        # works_mode：ok／error；works_page：一页几个（测翻页）
        self.works = {}
        self.works_mode = "ok"
        self.works_page = 20
        self.works_calls = []
        self.comments = [self.raw(CID1, "拍得真好看呀", str(NOON - 600), "3", "0"),
                         self.raw(CID2, "请问这个多少钱", str(NOON - 500), "0", "0")]

    @staticmethod
    def raw(cid, text, ts, digg, replies, author=False):
        return {"comment_id": cid, "text": text, "create_time": ts, "digg_count": digg, "reply_count": replies,
                "level": 1, "status": 1, "is_author": author,
                "user_info": {"user_id": "@u/" + cid, "screen_name": "粉丝" + cid[-3:], "avatar_url": "https://a/b"},
                "reply_to_user_info": {"user_id": "", "screen_name": "", "avatar_url": ""}}

    @staticmethod
    def sub_raw(rid, text, author=False):
        """楼中楼里的一条回复（level 2）。author＝号主自己回的。"""
        return {**World.raw(rid, text, str(NOON - 100), "0", "0", author=author), "level": 2}

    # HTTP 读
    def http(self, path, params):
        if self.reads_fail:
            return requests.ConnectionError("网络不通")
        if path == "/aweme/v1/creator/comment/reply/list/":
            self.sub_calls.append(dict(params))
            items = self.sub.get(params["comment_id"])
            if items is None:
                return Resp.js({"status_code": 4, "status_msg": "啊哦，服务器打瞌睡了"})
            return Resp.js({"status_code": 0, "has_more": False, "cursor": len(items),
                            "comment_info_list": copy.deepcopy(items)})
        if path.startswith("/aweme/v1/creator/item/list/"):
            return Resp.js({"status_code": 0, "has_more": False, "cursor": "1762900000000", "total_count": 1,
                            "item_info_list": [{"item_id": ITEM, "item_id_plain": "7000000000000000001",
                                                "title": "我的作品", "create_time": "1762800000",
                                                "comment_count": len(self.comments), "cover_image_url": "https://c/d",
                                                "item_link": "https://e/f", "media_type": 4, "duration": 1000}]})
        if path.startswith("/aweme/v1/creator/comment/list/"):
            assert params["item_id"] == ITEM and params["sort"] == "TIME"
            return Resp.js({"status_code": 0, "has_more": False, "cursor": 0, "total_count": len(self.comments),
                            "comment_info_list": copy.deepcopy(self.comments)})
        if path.startswith("/web/api/media/user/info/"):
            return Resp.js({"status_code": 0, "user": {"uid": "UID-SELF", "nickname": "我的号"}})
        if path == "/web/api/creator/item/mget":
            self.metrics_calls.append(dict(params))
            if self.metrics_mode == "error":
                return Resp.js({"status_code": 5, "status_msg": "参数错误"})
            if self.metrics_mode == "login":
                return Resp.js({"status_code": 8, "status_msg": "用户未登录"})
            if self.metrics_mode == "verify":
                return Resp.js({"status_code": 2190, "status_msg": "verify_required"})
            ids = params["ids"].split(",")
            return Resp.js({"status_code": 0, "BaseResp": {"StatusCode": 0},
                            "items": [{"id": i, "metrics": dict(self.metrics[i])} for i in ids if i in self.metrics]})
        if path == "/janus/douyin/creator/pc/work_list":
            self.works_calls.append(dict(params))
            if self.works_mode == "error":
                return Resp.js({"status_code": 5, "status_msg": "参数错误"})
            order = list(self.works)
            start = int(params["max_cursor"])
            page = order[start:start + self.works_page]
            more = start + self.works_page < len(order)
            return Resp.js({"status_code": 0, "has_more": more, "max_cursor": start + len(page), "min_cursor": start,
                            "total": len(order),
                            "aweme_list": [{"aweme_id": i, "statistics": {"aweme_id": i, **self.works[i]}} for i in page]})
        raise AssertionError(path)

    # 页面里的 fetch
    def fetch(self, url, method, body):
        if "/comment/list/" in url or "/item/list/" in url or "/user/info/" in url or "/reply/list" in url:
            from urllib.parse import parse_qsl, urlsplit
            parts = urlsplit(url)
            out = self.http(parts.path, dict(parse_qsl(parts.query)))
            if isinstance(out, Exception):
                raise CdpError("fetch", "页面里也读不了")
            return {"status": out.status_code, "text": out.text}
        assert method == "POST" and "/aweme/v1/creator/comment/reply/" in url
        data = json.loads(body)
        if self.reply_mode == "error":
            return {"status": 200, "text": json.dumps({"status_code": 4, "status_msg": "服务器打瞌睡了"})}
        if self.reply_mode == "verify":
            return {"status": 200, "text": json.dumps({"status_code": 2190, "status_msg": "verify_required"})}
        if self.reply_mode == "gateway":
            return {"status": 502, "text": "<html><a href='/login'>登录</a> Bad Gateway</html>"}
        if self.reply_mode == "login":
            return {"status": 200, "text": "<html><title>登录</title><a href='/login'>login</a></html>"}
        self.replies.append(data)
        if self.reply_mode == "ignored":
            return {"status": 200, "text": json.dumps({"status_code": 0})}
        if self.reply_mode == "empty":
            for c in self.comments:                 # 平台收下了，但没回任何内容；评论数照加
                if c["comment_id"] == data["comment_Id"]:
                    c["reply_count"] = str(int(c["reply_count"]) + 1)
            return {"status": 200, "text": ""}
        if self.reply_mode == "empty_lost":         # 回了空内容，评论数也没变（回复没记上）
            return {"status": 200, "text": ""}
        for c in self.comments:
            if c["comment_id"] == data["comment_Id"]:
                c["reply_count"] = str(int(c["reply_count"]) + 1)
        return {"status": 200, "text": json.dumps({"status_code": 0, "comment": {"text": data["text"]}})}


def make_client(world=None, state=STATE, **kw):
    world = world or World()
    pool = FakePool(world.fetch)
    client = DouyinClient(pool, http=FakeHttp(world.http), sleep=lambda s: None, **kw)
    client.import_session(copy.deepcopy(state))
    return client, world, pool


# ---------------------------------------------------------------- 映射

def test_map_post_from_sample():
    raw = sample("posts")["item_info_list"][0]
    p = map_post(raw)
    assert p["exportId"] == raw["item_id"] and p["exportId"].startswith("@")        # 评论接口要加密的那个
    assert p["commentCount"] == 2
    assert p["desc"]["description"] == raw["title"]                                            # 标题可以是空串
    assert p["desc"]["media"][0]["coverUrl"] == raw["cover_image_url"]
    assert p["createTime"] == 0                                                      # 样本里的时间已去敏，认不出就是 0
    assert p["itemIdPlain"] == raw["item_id_plain"]
    assert service.post_title(p) == raw["title"] and service.post_cover(p) == "<url>"


@pytest.mark.parametrize("value,expected", [
    ("1762800000", 1762800000),                       # 秒
    ("1762800000123", 1762800000),                    # 毫秒
    (1762800000, 1762800000),
    ("2025-11-11 03:20:00", calendar.timegm((2025, 11, 10, 19, 20, 0))),   # 没写时区的按东八区算
    ("2025-11-11T03:20:00Z", calendar.timegm((2025, 11, 11, 3, 20, 0))),   # 带 Z 的是 UTC
    ("发布于2023年04月21日 23:01", calendar.timegm((2023, 4, 21, 15, 1, 0))),   # 作品列表的真实写法，东八区，到分钟
    ("2026年1月5日 08:05:09", calendar.timegm((2026, 1, 5, 0, 5, 9))),
    ("发布于2023年02月30日 23:01", 0),                 # 没有这一天：认不出
    ("<text len=20>", 0), ("", 0), (None, 0)])
def test_post_create_time_formats(value, expected):
    assert map_post({"item_id": "@x", "create_time": value})["createTime"] == expected


def test_map_comment_from_sample():
    raw = sample("comments")["comment_info_list"][0]
    c = map_comment(raw, self_uid="UID-SELF", self_nickname="我的号")
    assert c["commentId"] == raw["comment_id"] and c["commentId"].startswith("@")
    assert c["commentContent"] == raw["text"]
    assert c["commentNickname"] == raw["user_info"]["screen_name"]
    assert c["commentHeadurl"] == raw["user_info"]["avatar_url"]
    assert c["username"] == raw["user_info"]["user_id"]
    assert c["levelTwoComment"] == []                                                # 只读顶层，不依赖楼中楼
    # 样本是脱敏过的（数字都换成「<text len=1>」）：回复数看不懂 → None（不知道），不当成 0
    assert c["commentCreatetime"] == 0 and c["commentLikeCount"] == 0 and c["replyCount"] is None
    assert c["images"] == ["<url>"] and c["isAuthor"] is False


def test_map_comment_string_numbers_become_ints():
    raw = World.raw(CID1, "好", "1762900000", "12", "3")
    c = map_comment(raw)
    assert (c["commentCreatetime"], c["commentLikeCount"], c["replyCount"]) == (1762900000, 12, 3)


def test_map_comment_author_is_self():
    """评论里没有明文 uid：is_author 的评论算号主自己的，过滤规则才认得出（不会回复自己）。"""
    raw = World.raw(CID1, "谢谢大家的支持", "1762900000", "0", "0", author=True)
    c = map_comment(raw, self_uid="UID-SELF", self_nickname="我的号")
    assert c["username"] == "UID-SELF" and c["commentNickname"] == "我的号"
    from sph_reply import filters
    assert filters.is_self(c, "我的号", "UID-SELF", strict=True)
    other = map_comment(World.raw(CID2, "路过", "1762900000", "0", "0"), self_uid="UID-SELF", self_nickname="我的号")
    assert not filters.is_self(other, "我的号", "UID-SELF", strict=True)


# ---------------------------------------------------------------- 读

def test_list_posts_reads_over_http_with_session_cookie():
    client, world, pool = make_client()
    posts = client.list_posts(20)
    assert [p["exportId"] for p in posts] == [ITEM] and posts[0]["commentCount"] == 2
    assert pool.keys == []                                              # 读不开浏览器
    http = client.http
    assert http.trust_env is False
    assert http.cookies.get("sessionid", domain=".douyin.com") == "s3cret"
    url, params, headers = http.calls[0]
    assert url == "https://creator.douyin.com/aweme/v1/creator/item/list/"
    assert params["cursor"] == "" and params["aid"] == "2906"
    assert "HeadlessChrome" not in headers["User-Agent"] and headers["Referer"].startswith("https://creator.douyin.com/")


def test_map_metrics_from_sample():
    """item/mget 的真实样本（去敏）：四个数都在 metrics 里；去敏后的值看不懂 → 不放（不当成 0）。"""
    raw = sample("metrics")["items"][0]
    assert {"view_count", "like_count", "favorite_count", "share_count"} <= set(raw["metrics"])
    assert D.map_metrics(raw) == {}


def test_map_metrics_string_numbers_and_missing_keys():
    raw = {"id": "7", "metrics": {"view_count": "37", "like_count": "5", "favorite_count": "2", "share_count": "1"}}
    assert D.map_metrics(raw) == {"readCount": 37, "likeCount": 5, "favCount": 2, "forwardCount": 1}
    assert D.map_metrics({"id": "7", "metrics": {"view_count": 12, "like_count": "x"}}) == {"readCount": 12}
    assert D.map_metrics({"id": "7"}) == {} and D.map_metrics({"id": "7", "metrics": None}) == {}


def test_list_posts_carries_plays_likes_favs_and_shares():
    """作品列表接口只给评论数；播放、赞、收藏、转发另用作品详情页的 item/mget 读（纯 HTTP，一次读全部作品）。"""
    client, world, pool = make_client(clock=lambda: 1000.0)
    post = client.list_posts(20)[0]
    assert (post["readCount"], post["likeCount"], post["favCount"], post["forwardCount"]) == (37, 5, 2, 1)
    assert post["commentCount"] == 2
    url, params, headers = next(c for c in client.http.calls if c[0].endswith("/item/mget"))
    assert url == "https://creator.douyin.com/web/api/creator/item/mget"
    assert params == {"ids": "7000000000000000001", "fields": "metrics", "aid": "2906"}
    assert headers["Agw-Js-Conv"] == "str" and headers["Referer"].startswith("https://creator.douyin.com/")
    assert pool.keys == []                                              # 不开浏览器


def test_metrics_are_read_at_most_every_five_minutes_unless_a_new_post_shows_up():
    now = [1000.0]
    client, world, _ = make_client(clock=lambda: now[0])
    client.list_posts(20)
    now[0] += 60
    world.metrics["7000000000000000001"]["view_count"] = "40"
    assert client.list_posts(20)[0]["readCount"] == 37                  # 一分钟后：用上次读到的，不再问平台
    assert len(world.metrics_calls) == 1
    now[0] += D.METRICS_TTL
    assert client.list_posts(20)[0]["readCount"] == 40                  # 过了五分钟才重读
    assert len(world.metrics_calls) == 2
    client._metrics.clear()                                             # 冒出一个没读过的作品：马上读
    client.list_posts(20)
    assert len(world.metrics_calls) == 3


def test_metrics_failure_leaves_the_counts_out_and_retries_after_a_minute():
    now = [1000.0]
    client, world, _ = make_client(clock=lambda: now[0])
    world.metrics_mode = "error"
    posts = client.list_posts(20)
    assert [p["exportId"] for p in posts] == [ITEM] and "readCount" not in posts[0]   # 同步照常
    now[0] += 30
    client.list_posts(20)
    assert len(world.metrics_calls) == 1                                # 半分钟内不再试
    world.metrics_mode = "ok"
    now[0] += D.METRICS_RETRY
    assert client.list_posts(20)[0]["readCount"] == 37
    assert len(world.metrics_calls) == 2


def test_metrics_for_a_post_the_platform_leaves_out_are_not_asked_again_every_round():
    now = [1000.0]
    client, world, _ = make_client(clock=lambda: now[0])
    world.metrics.clear()                                               # 平台没回这个作品
    assert "readCount" not in client.list_posts(20)[0]
    now[0] += 15
    client.list_posts(20)
    assert len(world.metrics_calls) == 1


@pytest.mark.parametrize("mode", ["login", "verify"])
def test_metrics_login_lost_or_verify_does_not_fail_the_sync_and_backs_off(mode):
    """作品列表已经读到了，只是这几个数读不到（说没登录／要验证）：这次不带这几个数，一分钟后再试，
    不因为几个统计数字让整轮同步失败（真掉线时接着读评论自然会报）。"""
    now = [1000.0]
    client, world, _ = make_client(clock=lambda: now[0])
    world.metrics_mode = mode
    posts = client.list_posts(20)
    assert [p["exportId"] for p in posts] == [ITEM] and "readCount" not in posts[0]
    client.list_posts(20)
    assert len(world.metrics_calls) == 1
    now[0] += D.METRICS_RETRY
    world.metrics_mode = "ok"
    assert client.list_posts(20)[0]["readCount"] == 37


def test_plays_come_from_the_works_list_which_is_live():
    """item/mget 的播放数是平台离线算的（metrics_offline_update_time），新作品多半还是 0；作品管理列表（work_list）
    的 statistics.play_count 是实时的（号8 只有 1 个作品 mget 有播放数）。
    两个都读到时以作品管理列表为准；纯 HTTP，不开浏览器。"""
    client, world, pool = make_client(clock=lambda: 1000.0)
    world.metrics["7000000000000000001"]["view_count"] = "0"
    world.works = {"7000000000000000001": {"play_count": 291, "digg_count": 6, "collect_count": 3, "share_count": 2,
                                           "forward_count": 9, "comment_count": 2, "live_watch_count": 0}}
    post = client.list_posts(20)[0]
    assert (post["readCount"], post["likeCount"], post["favCount"], post["forwardCount"]) == (291, 6, 3, 2)
    assert world.works_calls == [{"status": "0", "count": "20", "max_cursor": "0", "aid": "2906"}]
    assert pool.keys == []


def test_map_work_stats_from_sample():
    raw = sample("worklist")["aweme_list"][0]
    assert D.map_work_stats(raw) == {"readCount": 84, "likeCount": 0, "favCount": 0, "forwardCount": 0}
    assert D.map_work_stats({"aweme_id": "1"}) == {} and D.map_work_stats({"statistics": {"play_count": "x"}}) == {}


def test_works_list_pages_until_every_post_is_found():
    client, world, _ = make_client(clock=lambda: 1000.0)
    world.works_page = 2
    world.works = {f"70000000000000009{i:02d}": {"play_count": 1} for i in range(4)}
    world.works["7000000000000000001"] = {"play_count": 55}
    assert client.list_posts(20)[0]["readCount"] == 55
    assert [c["max_cursor"] for c in world.works_calls] == ["0", "2", "4"]


def test_works_list_stops_after_a_few_pages():
    client, world, _ = make_client(clock=lambda: 1000.0)
    world.works_page = 1
    world.works = {f"70000000000000009{i:02d}": {"play_count": 1} for i in range(10)}
    assert client.list_posts(20)[0]["readCount"] == 37                  # 没找到：用 mget 的
    assert len(world.works_calls) == D.WORK_PAGES


def test_works_list_failure_keeps_the_last_live_counts_and_retries_after_a_minute():
    now = [1000.0]
    client, world, _ = make_client(clock=lambda: now[0])
    world.works = {"7000000000000000001": {"play_count": 291, "digg_count": 6, "collect_count": 3, "share_count": 2}}
    assert client.list_posts(20)[0]["readCount"] == 291
    world.works_mode = "error"
    world.metrics["7000000000000000001"]["view_count"] = "0"
    now[0] += D.METRICS_TTL
    assert client.list_posts(20)[0]["readCount"] == 291                 # 不退回 mget 的离线 0
    now[0] += D.METRICS_RETRY
    world.works_mode = "ok"
    world.works["7000000000000000001"]["play_count"] = 300
    assert client.list_posts(20)[0]["readCount"] == 300                 # 一分钟后再试
    assert len(world.works_calls) == 3


def test_works_list_alone_is_enough_when_mget_fails():
    client, world, _ = make_client(clock=lambda: 1000.0)
    world.metrics_mode = "error"
    world.works = {"7000000000000000001": {"play_count": 12, "digg_count": 1, "collect_count": 0, "share_count": 0}}
    assert client.list_posts(20)[0]["readCount"] == 12


def test_list_comments_paginates():
    pages = {"0": ([World.raw("@c/%d" % i, "评论%d" % i, "1762900000", "0", "0") for i in range(2)], True, 2),
             "2": ([World.raw("@c/%d" % i, "评论%d" % i, "1762900000", "0", "0") for i in range(2, 3)], False, 3)}
    seen = []

    def http(path, params):
        seen.append(params["cursor"])
        items, more, nxt = pages[params["cursor"]]
        return Resp.js({"status_code": 0, "comment_info_list": items, "has_more": more, "cursor": nxt})

    client, _, _ = make_client()
    client.http.handler = http
    comments = client.list_comments(ITEM)
    assert [c["commentContent"] for c in comments] == ["评论0", "评论1", "评论2"]
    assert seen == ["0", "2"]


def test_list_comments_stops_when_cursor_does_not_advance():
    def http(path, params):
        return Resp.js({"status_code": 0, "has_more": True, "cursor": 0,
                        "comment_info_list": [World.raw("@c/1", "同一条", "1762900000", "0", "0")]})

    client, _, _ = make_client()
    client.http.handler = http
    assert len(client.list_comments(ITEM)) == 1                          # 不会死循环


def test_read_falls_back_to_page_fetch_once():
    world = World()
    world.reads_fail = False
    client, world, pool = make_client(world)
    failures = []

    def http(path, params):
        failures.append(path)
        return requests.ConnectionError("连不上")

    client.http.handler = http
    posts = client.list_posts(20)                                       # 页面里的 fetch 走的是 world.http（没坏）
    assert [p["exportId"] for p in posts] == [ITEM]
    # HTTP 只试一次；播放这些数只走 HTTP，读不到就算了（不为它开浏览器）
    assert failures == ["/aweme/v1/creator/item/list/", D.ITEM_METRICS, D.WORK_LIST]
    assert "readCount" not in posts[0]
    assert pool.keys == [("douyin:UID-SELF", "acct-douyin-test", True)]
    assert pool.page_obj.gotos and pool.page_obj.fetches[0]["method"] == "GET"
    assert "item/list/" in pool.page_obj.fetches[0]["url"]


def test_read_error_after_fallback_is_channels_error():
    client, world, _ = make_client()
    world.reads_fail = True
    client.http.handler = lambda path, params: requests.ConnectionError("连不上")
    with pytest.raises(ChannelsError) as e:
        client.list_comments(ITEM)
    assert not isinstance(e.value, AuthExpired)


def test_identity_is_fetched_when_session_has_none():
    """扫码登录的会话状态里只有 cookie 和资料夹，没有 uid、昵称：第一次要用时问一次。"""
    state = {"cookies": STATE["cookies"], "profile": "acct-douyin-test"}
    client, _, _ = make_client(state=state)
    assert client.finder_username == "UID-SELF" and client.nickname == "我的号"
    assert client.export_session()["uid"] == "UID-SELF"


def test_comments_from_the_author_are_marked_self():
    client, world, _ = make_client()
    world.comments.append(World.raw("@cmt/own==", "感谢支持", str(NOON - 400), "0", "0", author=True))
    comments = client.list_comments(ITEM)
    own = [c for c in comments if c["commentId"] == "@cmt/own=="][0]
    assert own["username"] == "UID-SELF" and own["commentNickname"] == "我的号"


# ---------------------------------------------------------------- 写

def test_reply_body():
    client, world, pool = make_client()
    comment = client.list_comments(ITEM)[0]
    client.reply(ITEM, comment, "谢谢支持")
    page = pool.page_obj
    sent = [f for f in page.fetches if f["method"] == "POST"]
    assert len(sent) == 1
    assert sent[0]["url"].startswith("https://creator.douyin.com/aweme/v1/creator/comment/reply/")
    body = json.loads(sent[0]["body"])
    assert body == {"comment_Id": CID1, "item_id": ITEM, "text": "谢谢支持"}      # 大写 I；没有 reply_id
    assert "reply_id" not in body and "reply_to_reply_id" not in body
    assert pool.keys[-1][0] == "douyin:UID-SELF"
    assert page.gotos == ["https://creator.douyin.com/creator-micro/interactive/comment"]


def test_reply_ok_response_and_reply_count_up_is_confirmed():
    client, world, _ = make_client()
    world.reply_mode = "ok"
    client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢")           # 不抛就是确认了
    assert len(world.replies) == 1


def test_reply_ok_response_alone_is_not_enough():
    """接口回 status_code 0 只算「收下了」：重读看不到回复数增加（假成功），一律记不确定。"""
    client, world, _ = make_client()
    world.reply_mode = "ignored"
    with pytest.raises(NeedsManualCheck) as e:
        client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢")
    assert e.value.code is None and len(world.replies) == 1
    assert "抖音" in str(e.value) and "核对" in str(e.value)


NO_BASELINE = "发送前读不到这条评论现在的回复数，为免重复回复，这次没发"


def test_reply_without_a_readable_baseline_is_not_sent():
    """F2：发送前读不到基准（网络错）就不发：明确没发出去（code 非 None），原因写清楚，浏览器也没碰。"""
    client, world, pool = make_client()
    comment = client.list_comments(ITEM)[0]
    world.reads_fail = True
    client.http.handler = lambda path, params: requests.ConnectionError("连不上")
    pool.handler = lambda url, method, body: CdpError("fetch", "页面里也读不了")
    with pytest.raises(ChannelsError) as e:
        client.reply(ITEM, comment, "谢谢")
    assert str(e.value) == NO_BASELINE and e.value.code is not None
    assert not isinstance(e.value, (NeedsManualCheck, AuthExpired, RiskControl))
    assert world.replies == []
    assert service.fail_reason(e.value) == NO_BASELINE            # 不会被当成「结果未确认」


def test_reply_not_sent_when_the_comment_is_missing_from_the_baseline_read():
    client, world, _ = make_client()
    comment = client.list_comments(ITEM)[0]
    world.comments = [c for c in world.comments if c["comment_id"] != CID1]       # 读得到列表，但找不到这条
    with pytest.raises(ChannelsError) as e:
        client.reply(ITEM, comment, "谢谢")
    assert str(e.value) == NO_BASELINE and e.value.code is not None and world.replies == []


def test_reply_not_sent_when_the_baseline_read_errors_on_the_api():
    client, world, _ = make_client()
    comment = client.list_comments(ITEM)[0]
    client.http.handler = lambda path, params: (
        Resp.js({"status_code": 5, "status_msg": "出错了"}) if "/comment/list/" in path else world.http(path, params))
    pool_handler = lambda url, method, body: {"status": 200, "text": json.dumps({"status_code": 5})}
    client.pool.handler = pool_handler
    with pytest.raises(ChannelsError) as e:
        client.reply(ITEM, comment, "谢谢")
    assert str(e.value) == NO_BASELINE and world.replies == []


class BusyPool(FakePool):
    @contextmanager
    def page(self, key, profile, cookies=None):
        from sph_reply.browser.pool import BrowserBusy
        raise BrowserBusy("这个账号的浏览器正在被别的任务使用")
        yield


def test_reply_browser_busy_is_its_own_not_sent_error():
    """M7：发送时拿不到浏览器（BrowserBusy）是 BrowserBusyError：明确没发出，引擎据此放回待发送、不算失败。"""
    from sph_reply.client import BrowserBusyError
    world = World()
    client = DouyinClient(BusyPool(world.fetch), http=FakeHttp(world.http), sleep=lambda s: None)
    client.import_session(copy.deepcopy(STATE))
    comment = client.list_comments(ITEM)[0]          # 读走纯 HTTP，不碰浏览器
    with pytest.raises(BrowserBusyError) as e:
        client.reply(ITEM, comment, "谢谢")
    assert e.value.code is not None and world.replies == []


class SwitchBusyPool(FakePool):
    """busy=True 时拿页面抛 BrowserBusy，否则照常。"""
    busy = True

    @contextmanager
    def page(self, key, profile, cookies=None):
        from sph_reply.browser.pool import BrowserBusy
        if self.busy:
            raise BrowserBusy("这个账号的浏览器正在被别的任务使用")
        with FakePool.page(self, key, profile, cookies) as pg:
            yield pg


def _busy_client():
    world = World()
    pool = SwitchBusyPool(world.fetch)
    client = DouyinClient(pool, http=FakeHttp(world.http), sleep=lambda s: None)
    client.import_session(copy.deepcopy(STATE))
    return client, world, pool


def test_after_post_a_failed_readback_with_busy_browser_stays_unconfirmed_not_busy():
    """锁定「不会回两次」：POST 发出后，回读时 HTTP 读失败、页面又忙 → 结果未确认（code None），不能是 BrowserBusyError
    （否则引擎会把已经发出的回复放回待发送再发一次）。"""
    from sph_reply.client import BrowserBusyError
    client, world, pool = _busy_client()
    comment = client.list_comments(ITEM)[0]
    pool.busy = False
    real_fetch = world.fetch

    def fetch(url, method, body):
        out = real_fetch(url, method, body)
        if method == "POST":
            pool.busy = True                                     # 发完之后浏览器被占了
            client.http.handler = lambda path, params: requests.ConnectionError("连不上")
        return out

    pool.handler = fetch
    world.reply_mode = "empty_lost"
    with pytest.raises(NeedsManualCheck) as e:
        client.reply(ITEM, comment, "谢谢")
    assert e.value.code is None and not isinstance(e.value, BrowserBusyError)
    assert service.fail_reason(e.value).startswith(service.UNCONFIRMED)
    assert len(world.replies) == 1


def test_baseline_read_with_http_failure_and_busy_browser_is_busy_and_nothing_is_sent():
    from sph_reply.client import BrowserBusyError
    client, world, pool = _busy_client()
    comment = client.list_comments(ITEM)[0]
    client.http.handler = lambda path, params: requests.ConnectionError("连不上")
    with pytest.raises(BrowserBusyError):
        client.reply(ITEM, comment, "谢谢")
    assert world.replies == []


def test_reply_refused_because_it_already_has_replies_is_the_already_replied_error():
    from sph_reply.client import AlreadyReplied
    client, world, _ = make_client()
    world.comments[0]["reply_count"] = "2"
    with pytest.raises(AlreadyReplied) as e:
        client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢")
    assert e.value.code is not None


def test_new_row_replied_message_uses_the_platform_name():
    assert service.replied_elsewhere_msg("douyin") == service.REPLIED_ELSEWHERE_MSG
    assert "快手里查看" in service.replied_elsewhere_msg("kuaishou") and "抖音" not in service.replied_elsewhere_msg("kuaishou")


def test_reply_refused_when_comment_already_has_replies():
    """看不到是谁回的（可能是号主在 App 里回过）：不发，明确没发出（code 非 None）。"""
    client, world, pool = make_client()
    world.comments[0]["reply_count"] = "2"
    with pytest.raises(ChannelsError) as e:
        client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢")
    assert e.value.code is not None and not isinstance(e.value, NeedsManualCheck)
    assert "已经有回复" in str(e.value) and "抖音里查看" in str(e.value)
    assert "打瞌睡" in str(e.value)                                    # 读楼中楼失败，原因写明抖音返回了什么
    assert world.replies == []                                         # 没发（页面可能为了读楼中楼开过，但没有 POST）


def test_reply_confirmed_by_reply_count_going_up():
    """回复接口没回内容，但重读时这条评论的回复数加了 1：算确认。"""
    client, world, _ = make_client()
    world.reply_mode = "empty"
    client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢")
    assert len(world.replies) == 1


def test_reply_count_baseline_is_read_fresh():
    """同步之后别人（或号主在 App 里）回过：库里存的回复数已经旧了。发之前现读，读到有回复就不发。"""
    client, world, pool = make_client()
    stale = client.list_comments(ITEM)[0]                              # 同步时 reply_count == 0
    world.comments[0]["reply_count"] = "1"                             # 之后有人回了一条
    with pytest.raises(ChannelsError) as e:
        client.reply(ITEM, stale, "谢谢")
    assert e.value.code is not None and world.replies == []


def test_reply_not_seen_on_readback_is_unconfirmed():
    client, world, _ = make_client()
    world.reply_mode = "empty_lost"
    with pytest.raises(ChannelsError) as e:
        client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢")
    assert e.value.code is None                                        # service 认的「结果未确认」
    assert not isinstance(e.value, (AuthExpired, RiskControl))
    assert service.fail_reason(e.value).startswith(service.UNCONFIRMED)


def test_any_unexpected_error_while_reading_back_is_unconfirmed():
    """锁定「不会回两次」：发出之后回读时出了任何意外的错（不只是 ChannelsError），都只算「没看到」→ 结果未确认。"""
    client, world, _ = make_client()
    comment = client.list_comments(ITEM)[0]
    real_fetch = world.fetch

    def fetch(url, method, body):
        out = real_fetch(url, method, body)
        if method == "POST":
            client.http.handler = lambda path, params: ValueError("意外")
        return out

    client.pool.handler = fetch
    with pytest.raises(NeedsManualCheck):
        client.reply(ITEM, comment, "谢谢")


def test_reply_page_error_after_sending_is_unconfirmed_unless_readback_sees_it():
    client, world, pool = make_client()
    pool.handler = lambda url, method, body: (world.fetch(url, method, body) if method == "GET"
                                              else CdpError("fetch", "页面断了"))
    with pytest.raises(ChannelsError) as e:
        client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢")
    assert e.value.code is None


def test_rejected_reply_is_a_definite_failure():
    client, world, _ = make_client()
    world.reply_mode = "error"
    with pytest.raises(ChannelsError) as e:
        client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢")
    assert e.value.code == 4 and not isinstance(e.value, (AuthExpired, RiskControl))


def test_verify_required_raises_risk():
    client, world, _ = make_client()
    world.reply_mode = "verify"
    with pytest.raises(RiskControl) as e:
        client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢")
    assert isinstance(e.value, ChannelsError) and e.value.code is not None
    assert world.replies == []
    assert "验证" in str(e.value)


def test_verify_required_on_read_raises_risk():
    client, world, pool = make_client()
    client.http.handler = lambda path, params: Resp.js({"status_code": 2190, "status_msg": "verify_required"})
    with pytest.raises(RiskControl):
        client.list_comments(ITEM)
    assert pool.keys == []                                              # 风控不回落、不重试


def test_auth_expired_on_login_redirect():
    client, _, pool = make_client()
    client.http.handler = lambda path, params: Resp("", 302, {"Location": "https://creator.douyin.com/login/?next=x"})
    with pytest.raises(AuthExpired) as e:
        client.list_posts(20)
    assert "登录" in str(e.value)
    # 不回落去页面里读同一个接口；只开一次浏览器（不写我们的 cookie）问「我是谁」，拿了它的 cookie 再读还是失效
    assert pool.keys == [("douyin:UID-SELF", "acct-douyin-test", False)]
    assert [f["url"].split("?")[0] for f in pool.page_obj.fetches] == ["https://creator.douyin.com/web/api/media/user/info/"]


def test_auth_expired_on_not_logged_in_status_code():
    client, _, _ = make_client()
    client.http.handler = lambda path, params: Resp.js({"status_code": 8, "status_msg": "用户未登录"})
    with pytest.raises(AuthExpired):
        client.check_login()
    with pytest.raises(AuthExpired):
        client.ping()


def test_auth_expired_when_reply_hits_login_page():
    client, world, _ = make_client()
    world.reply_mode = "login"
    with pytest.raises(AuthExpired):
        client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢")


def test_check_login_tolerates_risk_control():
    """要验证说明号还登着：check_login 不能因此让引擎把号当成登录失效。"""
    client, _, _ = make_client()
    client.http.handler = lambda path, params: Resp.js({"status_code": 2190, "status_msg": "verify_required"})
    client.check_login()


def test_export_session_returns_cookies_and_profile():
    client, _, _ = make_client()
    out = client.export_session()
    assert out["cookies"][0]["value"] == "s3cret" and out["profile"] == "acct-douyin-test"


def test_browser_is_opened_with_the_cookies_http_refreshed():
    """HTTP 读时平台刷新过的 cookie（Set-Cookie 进了会话）：开浏览器时带新值，不拿扫码那时的旧值盖浏览器。"""
    client, world, pool = make_client()
    client.http.cookies.set("sessionid", "refreshed", domain=".douyin.com", path="/")
    comment = client.list_comments(ITEM)[0]
    client.reply(ITEM, comment, "谢谢支持")
    sent = {c["name"]: c["value"] for c in pool.cookie_args[-1]}
    assert sent["sessionid"] == "refreshed"


def test_refreshed_cookie_is_matched_by_name_domain_and_path_and_keeps_its_new_expiry():
    """同名不同域的 cookie 不能拿错：按名字＋域＋路径对上存下的那个，值和到期时间都用会话里现在的。"""
    state = copy.deepcopy(STATE)
    state["cookies"][0]["expires"] = 2000000000.0
    client, _, _ = make_client(state=state)
    client.http.cookies.set("sessionid", "renewed", domain=".douyin.com", path="/", expires=2100000000)
    client.http.cookies.set("sessionid", "elsewhere", domain="www.douyin.com", path="/", expires=2200000000)
    out = client.export_session()["cookies"]
    assert len(out) == 1
    assert out[0]["value"] == "renewed" and out[0]["expires"] == 2100000000


def test_newer_cookies_the_browser_holds_are_carried_back():
    """浏览器用过之后，把它手上抖音的、比我们新的 cookie 拿回来：之后的 HTTP 读、存回库、下次开浏览器都用新的。
    只认到期时间更晚的（刷新过的会往后延）；别的网站的 cookie 不拿；比我们旧的不拿。"""
    state = copy.deepcopy(STATE)
    state["cookies"][0]["expires"] = 2000000000.0
    state["cookies"].append({"name": "sid_guard", "value": "g-old", "domain": ".douyin.com", "path": "/",
                             "expires": 2000000000.0})
    client, world, pool = make_client(state=state)
    pool.jar = [{"name": "sessionid", "value": "older", "domain": ".douyin.com", "path": "/", "expires": 1900000000.0},
                {"name": "sid_guard", "value": "g-new", "domain": ".douyin.com", "path": "/", "expires": 2100000000.0,
                 "size": 30, "session": False},
                {"name": "ttwid", "value": "t1", "domain": ".douyin.com", "path": "/", "expires": 2100000000.0},
                {"name": "other", "value": "x", "domain": ".notdouyin.com", "path": "/", "expires": 2100000000.0}]
    comment = client.list_comments(ITEM)[0]
    client.reply(ITEM, comment, "谢谢支持")
    out = {c["name"]: c for c in client.export_session()["cookies"]}
    assert out["sid_guard"]["value"] == "g-new" and out["ttwid"]["value"] == "t1"
    assert out["sessionid"]["value"] == "s3cret"                        # 浏览器那份更旧：不拿
    assert "other" not in out and "size" not in out["sid_guard"]
    assert client.http.cookies.get("sid_guard", domain=".douyin.com") == "g-new"


def test_browser_cookies_that_cannot_be_read_are_ignored():
    client, world, pool = make_client()

    def broken():
        raise CdpError("cookies", "页面断了")

    comment = client.list_comments(ITEM)[0]
    real_page = pool.page

    @contextmanager
    def page(key, profile, cookies=None):
        with real_page(key, profile, cookies) as p:
            p.cookies = broken
            yield p

    pool.page = page
    client.reply(ITEM, comment, "谢谢支持")                             # 照常发出，不报错
    assert client.export_session()["cookies"][0]["value"] == "s3cret"


RENEWED = {"name": "sessionid", "value": "renewed", "domain": ".douyin.com", "path": "/", "expires": 2100000000.0}


def logged_out_over_http(client, world):
    """HTTP 这边的 sessionid 不是浏览器续过的那个 → 平台说没登录（status_code 8）。"""
    def http(path, params):
        if client.http.cookies.get("sessionid", domain=".douyin.com", path="/") != "renewed":
            return Resp.js({"status_code": 8, "status_msg": "用户未登录"})
        return world.http(path, params)
    client.http.handler = http


def test_login_lost_over_http_recovers_from_the_browsers_own_cookies():
    """HTTP 说没登录，浏览器资料夹里还登着（页面自己续过）：不往浏览器写我们的 cookie，问一次「我是谁」，
    还是这个号就把浏览器的抖音 cookie 拿过来，再读一次。"""
    client, world, pool = make_client(clock=lambda: 1000.0)
    logged_out_over_http(client, world)
    pool.jar = [dict(RENEWED), {"name": "ttwid", "value": "t9", "domain": ".douyin.com", "path": "/"}]
    posts = client.list_posts(20)
    assert [p["exportId"] for p in posts] == [ITEM]
    assert pool.cookie_args == [None]                                   # 开浏览器时没写我们的旧 cookie
    assert "/web/api/media/user/info/" in pool.page_obj.fetches[0]["url"]
    out = {c["name"]: c["value"] for c in client.export_session()["cookies"]}
    assert out["sessionid"] == "renewed" and out["ttwid"] == "t9"      # 会话 cookie 也照拿（这时浏览器说了算）
    assert pool.closed == []                                            # 救回来了：浏览器留着接着用


def test_login_lost_in_the_browser_too_is_still_auth_expired_and_tried_once_per_ten_minutes():
    now = [1000.0]
    client, world, pool = make_client(clock=lambda: now[0])
    logged_out_over_http(client, world)
    pool.handler = lambda url, method, body: {"status": 200, "text": json.dumps({"status_code": 8})}
    with pytest.raises(AuthExpired):
        client.list_posts(20)
    assert len(pool.keys) == 1
    assert pool.closed == ["douyin:UID-SELF"]       # 掉线的浏览器不留在池里（重新扫码后新 cookie 才写得进去）
    now[0] += 60
    with pytest.raises(AuthExpired):
        client.list_posts(20)
    assert len(pool.keys) == 1                                          # 十分钟内不再开浏览器试
    now[0] += D.RECOVER_EVERY
    with pytest.raises(AuthExpired):
        client.list_posts(20)
    assert len(pool.keys) == 2


def test_browser_logged_into_another_account_is_not_taken_over():
    client, world, pool = make_client(clock=lambda: 1000.0)
    logged_out_over_http(client, world)
    pool.jar = [dict(RENEWED)]
    pool.handler = lambda url, method, body: {
        "status": 200, "text": json.dumps({"status_code": 0, "user": {"uid": "SOMEONE-ELSE", "nickname": "别人"}})}
    with pytest.raises(AuthExpired):
        client.list_posts(20)
    assert client.export_session()["cookies"][0]["value"] == "s3cret"   # 没换成别人的 cookie
    assert pool.closed == ["douyin:UID-SELF"]


def test_without_a_known_uid_the_browser_is_not_asked():
    """不知道自己是哪个号就认不出浏览器里登的是不是同一个：不开浏览器试，照旧当登录失效。"""
    client, world, pool = make_client(state={**STATE, "uid": ""}, clock=lambda: 1000.0)
    logged_out_over_http(client, world)
    pool.jar = [dict(RENEWED)]
    with pytest.raises(AuthExpired):
        client.list_posts(20)
    assert pool.keys == [] and client.export_session()["cookies"][0]["value"] == "s3cret"


def test_release_browser_closes_this_accounts_browser():
    """重新扫码后 AccountManager 叫它：池里这个号开着的旧浏览器（拿的是旧登录）关掉，key 和发回复用的同一个。"""
    client, world, pool = make_client()
    client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢支持")
    client.release_browser()
    assert pool.closed == [pool.keys[-1][0]] == ["douyin:UID-SELF"]


def test_busy_browser_during_recovery_is_still_auth_expired():
    client, world, pool = make_client(clock=lambda: 1000.0)
    logged_out_over_http(client, world)

    @contextmanager
    def busy(key, profile, cookies=None):
        from sph_reply.browser.pool import BrowserBusy
        raise BrowserBusy("忙")
        yield  # pragma: no cover

    pool.page = busy
    with pytest.raises(AuthExpired):
        client.list_posts(20)
    assert pool.closed == []                        # 别人正在用，不去关


def test_a_cookie_sync_failure_after_sending_never_turns_a_sent_reply_into_an_error(monkeypatch):
    """回复发出去之后，收尾同步 cookie 出了任何错都吞掉：不然会被当成「没发出去」，可能重发（绝不回两次）。"""
    client, world, pool = make_client()
    comment = client.list_comments(ITEM)[0]

    def boom(got, *, force):
        raise RuntimeError("合并出错")

    monkeypatch.setattr(client, "_merge_browser_cookies", boom)
    client.reply(ITEM, comment, "谢谢支持")                             # 照常确认发出
    assert len(world.replies) == 1


def test_error_messages_never_contain_cookie_values():
    client, world, _ = make_client()
    messages = []
    client.http.handler = lambda path, params: Resp("<html>oops</html>", 500)
    world.reads_fail = True
    for call in (lambda: client.list_posts(20), lambda: client.list_comments(ITEM),
                 lambda: client.reply(ITEM, {"commentId": CID1}, "谢谢")):
        try:
            call()
        except ChannelsError as e:
            messages.append(str(e))
    assert messages and not any("s3cret" in m for m in messages)


def test_default_http_session_ignores_environment_proxies():
    assert DouyinClient(None).http.trust_env is False


# ---------------------------------------------------------------- 跟 service 走一遍

def cfg():
    c = load_config()
    c["reply"].update(mode="review", fallback_templates=["谢谢"])
    c["limits"].update(min_delay_sec=0, max_delay_sec=0)
    return c


def test_sync_with_douyin_client_end_to_end():
    client, world, pool = make_client()
    store, c = Store(), cfg()
    world.comments.append(World.raw("@cmt/own==", "感谢支持，欢迎常来", str(NOON - 400), "0", "0", author=True))
    r = service.sync(client, store, c, now=NOON)
    assert r["posts"] == 1 and r["fetched"] == 1 and r["failed"] == [] and r["bad"] == 0
    rows = {x["comment_id"]: x for x in store.all()}
    assert rows["@cmt/own=="]["status"] == "skipped" and rows["@cmt/own=="]["reason"] == "自己发的评论"
    assert rows[CID1]["status"] == "pending" and rows[CID1]["nickname"].startswith("粉丝")
    assert rows[CID1]["export_id"] == ITEM
    # 拟稿 → 确认 → 发出去
    service.draft(store, c, None, now=NOON)
    assert service.approve_all(store, NOON) >= 1
    out = service.send(client, store, c, sleep=lambda s: None, clock=lambda: NOON, max_count=1)
    assert out["sent"] == 1 and out["failed"] == 0
    sent = [x for x in store.all() if x["status"] == "sent"]
    assert len(sent) == 1
    assert world.replies == [{"comment_Id": sent[0]["comment_id"], "item_id": ITEM, "text": sent[0]["draft"]}]


def test_sync_stores_douyin_plays_and_keeps_them_when_a_later_read_fails():
    now = [1000.0]
    client, world, _ = make_client(clock=lambda: now[0])
    store, c = Store(), cfg()
    service.sync(client, store, c, now=NOON)
    post = store.get_post(ITEM)
    assert (post["read_count"], post["like_count"], post["fav_count"], post["forward_count"]) == (37, 5, 2, 1)
    world.metrics_mode = "error"
    now[0] += D.METRICS_TTL
    client._metrics.clear()
    service.sync(client, store, c, now=NOON + 15)
    post = store.get_post(ITEM)
    assert (post["read_count"], post["like_count"], post["fav_count"], post["forward_count"]) == (37, 5, 2, 1)


def test_sync_new_post_without_counts_starts_at_zero():
    client, world, _ = make_client()
    world.metrics_mode = "error"
    store, c = Store(), cfg()
    service.sync(client, store, c, now=NOON)
    post = store.get_post(ITEM)
    assert (post["read_count"], post["like_count"], post["fav_count"], post["forward_count"]) == (0, 0, 0, 0)


def test_send_with_unconfirmed_reply_goes_the_existing_uncertain_path():
    client, world, _ = make_client()
    store, c = Store(), cfg()
    service.sync(client, store, c, now=NOON)
    service.draft(store, c, None, now=NOON)
    service.approve_all(store, NOON)
    world.reply_mode = "empty_lost"
    out = service.send(client, store, c, sleep=lambda s: None, clock=lambda: NOON, max_count=1)
    assert out["sent"] == 0 and out["failed"] == 2          # 两条各试一次，都是结果未确认
    failed = [x for x in store.all() if x["status"] == "failed"]
    assert len(failed) == 2 and all(service.needs_confirm(x) for x in failed)   # 交给人：不自动重发
    assert len(world.replies) == 2


# ---------------------------------------------------------------- 账号管理器认得抖音客户端

def test_account_manager_builds_douyin_client_when_factory_does_not_know_it():
    from sph_reply.accounts import AccountManager
    from sph_reply.service import ActionError

    def refuse(platform):
        raise ActionError("这个平台即将支持")

    m = AccountManager.__new__(AccountManager)          # 只测 _client：不需要数据库
    m.client_factory, m.pool = refuse, FakePool(lambda *a: None)
    client = m._client("douyin", copy.deepcopy(STATE))
    assert isinstance(client, DouyinClient) and client.pool is m.pool and client.finder_username == "UID-SELF"
    with pytest.raises(ActionError):
        m._client("taobao", {})
    m.pool = None
    with pytest.raises(ActionError):
        m._client("douyin", copy.deepcopy(STATE))


# ---------------------------------------------------------------- 评审修正轮 1

def test_comment_text_with_verification_words_is_read_normally():
    """粉丝写了「滑块」「安全验证」「captcha」不能让整页读取变成风控。"""
    client, world, pool = make_client()
    world.comments[0]["text"] = "遇到滑块了，安全验证 captcha verify_required"
    comments = client.list_comments(ITEM)
    assert comments[0]["commentContent"].startswith("遇到滑块") and len(comments) == 2


def test_reply_echoing_verification_words_is_not_risk_control():
    client, world, _ = make_client()
    base = world.fetch

    def echo(url, method, body):
        if method == "POST":
            text = json.loads(body)["text"]
            world.replies.append(json.loads(body))
            world.comments[0]["reply_count"] = "1"
            return {"status": 200, "text": json.dumps({"status_code": 0, "comment": {"text": text}})}
        return base(url, method, body)

    client.pool.handler = echo
    client.reply(ITEM, client.list_comments(ITEM)[0], "遇到安全验证 captcha 滑块请别慌")


def test_verify_signal_in_top_level_key_or_html_page_is_risk():
    client, _, _ = make_client()
    client.http.handler = lambda path, params: Resp.js({"status_code": 7, "verify_required": True})
    with pytest.raises(RiskControl):
        client.list_posts(20)
    client.http.handler = lambda path, params: Resp("<html><div id='captcha_container'>verifycenter</div></html>")
    with pytest.raises(RiskControl):
        client.list_posts(20)


def test_gateway_error_page_with_login_link_is_not_auth_expired():
    client, world, _ = make_client()
    world.reply_mode = "gateway"
    with pytest.raises(NeedsManualCheck):                               # 5xx：不知道发没发出，读回也看不到
        client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢")


def test_reply_count_lookup_stops_at_the_target_comment():
    calls = []

    def http(path, params):
        calls.append(params["cursor"])
        first = params["cursor"] == "0"
        items = [World.raw(CID1 if first else "@c/late", "目标" if first else "后面", str(NOON - 9), "0", "0")]
        return Resp.js({"status_code": 0, "comment_info_list": items, "has_more": first, "cursor": 5})

    client, _, _ = make_client()
    client.http.handler = http
    assert client._reply_count(ITEM, CID1) == 0
    assert calls == ["0"]                                               # 第一页就找到，不再翻页


def test_new_comment_with_replies_goes_to_a_human():
    client, world, _ = make_client()
    world.comments[0]["reply_count"] = "1"
    store, c = Store(), cfg()
    service.sync(client, store, c, now=NOON)
    row = {x["comment_id"]: x for x in store.all()}[CID1]
    assert row["status"] == "flagged" and "已经有回复" in row["reason"] and "抖音里查看" in row["reason"]
    assert "读不到是谁回的" in row["reason"] and "打瞌睡" in row["reason"]   # 读过楼中楼、失败的说法
    service.draft(store, c, None, now=NOON)
    assert store.get(CID1)["status"] == "flagged"                       # 不拟稿、不发
    assert {x["comment_id"]: x for x in store.all()}[CID2]["status"] == "drafted"


def test_unconfirmed_stays_unconfirmed_after_the_next_sync_on_douyin():
    """抖音读不到楼中楼，同步不能下「已核对、没发出」的结论，人还是要确认才能重发。"""
    client, world, _ = make_client()
    store, c = Store(), cfg()
    service.sync(client, store, c, now=NOON)
    service.draft(store, c, None, now=NOON)
    service.approve_all(store, NOON)
    world.reply_mode = "ignored"
    service.send(client, store, c, sleep=lambda s: None, clock=lambda: NOON, max_count=1)
    failed = [x for x in store.all() if x["status"] == "failed"]
    assert failed and all(service.needs_confirm(x) for x in failed)
    assert "抖音里查看" in failed[0]["reason"] and "微信" not in failed[0]["reason"]
    service.sync(client, store, c, now=NOON + 60, force=True)
    after = [x for x in store.all() if x["status"] == "failed"]
    assert len(after) == len(failed) and all(service.needs_confirm(x) for x in after)
    assert not any(x["reason"] == service.CHECKED_MSG for x in store.all())


def test_interrupted_sending_is_parked_with_manual_wording_on_douyin():
    store = Store()
    store.add(comment_id="c1", export_id=ITEM, video_title="t", nickname="n", content="好看", created_at=NOON,
              status="pending", reason="", raw={"commentId": "c1"}, seen_at=NOON)
    store.transition("c1", ("pending",), "sending")
    assert service.park_interrupted(store, manual=True) == 1
    row = store.get("c1")
    assert service.needs_confirm(row) and "平台里查看" in row["reason"] and "下次同步会核对" not in row["reason"]


def test_caps_flag_thread_readback():
    from sph_reply.platforms.caps import PLATFORM_CAPS
    assert PLATFORM_CAPS["channels"]["thread_readback"] is True
    assert all(PLATFORM_CAPS[p]["thread_readback"] is False for p in ("douyin", "kuaishou", "xiaohongshu"))


# ---------------------------------------------------------------- 读楼中楼

def test_list_replies_reads_the_creator_reply_list():
    """页面点「查看N条回复」发的请求：GET /aweme/v1/creator/comment/reply/list，cursor/count/comment_id/aid，
    不带 item_id。号主自己的回复映射成号主 uid（filters.is_self 才认得出）。"""
    client, world, _ = make_client()
    world.sub[CID1] = [World.sub_raw("@r/1", "说得对"), World.sub_raw("@r/2", "谢谢喜欢", author=True)]
    got = client.list_replies(CID1, 2)
    assert [r["commentId"] for r in got] == ["@r/1", "@r/2"]
    assert got[1]["username"] == "UID-SELF" and got[1]["isAuthor"] is True
    assert got[0]["username"] != "UID-SELF" and got[0]["commentContent"] == "说得对"
    p = world.sub_calls[0]
    assert p["comment_id"] == CID1 and p["cursor"] == "0" and p["aid"] == D.AID and "item_id" not in p
    #  看页面代码：请求库会补结尾斜杠，每页 10 条（不带斜杠会先被 301，页面里的签名就对不上了）
    assert client.http.calls[-1][0].endswith("/aweme/v1/creator/comment/reply/list/") and p["count"] == "10"


def test_list_replies_that_cannot_be_read_completely_are_errors():
    client, world, _ = make_client()
    with pytest.raises(ChannelsError) as e:                             # 抖音报错（的样子）
        client.list_replies(CID1, 1)
    assert "打瞌睡" in str(e.value)
    world.sub[CID1] = []                                                # 有回复数却读到 0 条
    with pytest.raises(ChannelsError) as e:
        client.list_replies(CID1, 2)
    assert "0 条" in str(e.value)
    client.http.handler = lambda path, params: Resp.js({"status_code": 0, "has_more": False, "data": []})
    with pytest.raises(ChannelsError) as e:                             # 回应里没有回复列表：说出有哪些键
        client.list_replies(CID1, 1)
    assert "data" in str(e.value)
    pages = []

    def endless(path, params):
        pages.append(params["cursor"])
        n = len(pages)
        return Resp.js({"status_code": 0, "has_more": True, "cursor": n,
                        "comment_info_list": [World.sub_raw(f"@r/{n}", "又一条")]})
    client.http.handler = endless
    with pytest.raises(ChannelsError):                                  # 翻了 5 页还没完：看不全就当看不到
        client.list_replies(CID1, 99)
    assert len(pages) == D.REPLY_MAX_PAGES


def test_list_replies_login_lost_is_still_auth_expired():
    client, _, _ = make_client()
    client.http.handler = lambda path, params: Resp.js({"status_code": 8, "status_msg": "用户未登录"})
    with pytest.raises(AuthExpired):
        client.list_replies(CID1, 1)


def test_reply_not_sent_when_the_owner_already_replied_in_the_app():
    from sph_reply.client import AlreadyReplied
    client, world, _ = make_client()
    world.comments[0]["reply_count"] = "1"
    world.sub[CID1] = [World.sub_raw("@r/1", "谢谢喜欢", author=True)]
    with pytest.raises(AlreadyReplied) as e:
        client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢")
    assert e.value.code is not None and "回复过" in str(e.value) and world.replies == []


def test_reply_sent_when_existing_replies_are_all_from_others():
    client, world, _ = make_client()
    world.comments[0]["reply_count"] = "1"
    world.sub[CID1] = [World.sub_raw("@r/1", "我也觉得")]
    client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢")          # 回读看到回复数 1 → 2，算确认
    assert len(world.replies) == 1 and world.comments[0]["reply_count"] == "2"


# ---- 楼中楼读不到时，人工确认过才发 ----

def test_reply_with_unreadable_replies_is_the_replies_unreadable_error():
    from sph_reply.client import AlreadyReplied, RepliesUnreadable
    client, world, _ = make_client()
    world.comments[0]["reply_count"] = "1"                              # 楼中楼接口回错误 4
    with pytest.raises(RepliesUnreadable) as e:
        client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢")
    assert isinstance(e.value, AlreadyReplied) and e.value.code is not None and world.replies == []
    assert "打瞌睡" in str(e.value)


def test_reply_after_a_person_checked_is_sent_even_if_replies_cannot_be_read():
    """使用者到抖音里看过、确认号主没回过：楼中楼读不到也照发，回读回复数 1 → 2 算确认。"""
    client, world, _ = make_client()
    world.comments[0]["reply_count"] = "1"
    client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢", person_checked=True)
    assert len(world.replies) == 1 and world.comments[0]["reply_count"] == "2"


def test_person_checked_does_not_override_a_readable_owner_reply():
    from sph_reply.client import AlreadyReplied, RepliesUnreadable
    client, world, _ = make_client()
    world.comments[0]["reply_count"] = "1"
    world.sub[CID1] = [World.sub_raw("@r/1", "谢谢喜欢", author=True)]
    with pytest.raises(AlreadyReplied) as e:
        client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢", person_checked=True)
    assert not isinstance(e.value, RepliesUnreadable) and "回复过" in str(e.value) and world.replies == []


def test_owner_reply_seen_in_a_partial_read_is_never_sent_even_after_a_person_checked():
    from sph_reply.client import AlreadyReplied, RepliesUnreadable
    client, world, _ = make_client()
    world.comments[0]["reply_count"] = "3"                              # 只读到 1 条（没读全），里面就有号主
    world.sub[CID1] = [World.sub_raw("@r/1", "谢谢喜欢", author=True)]
    for checked in (False, True):
        with pytest.raises(AlreadyReplied) as e:
            client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢", person_checked=checked)
        assert not isinstance(e.value, RepliesUnreadable) and "回复过" in str(e.value)
    assert world.replies == []


def _replies_then_failure(client, first_page):
    """楼中楼第 1 页回 first_page（has_more=true），第 2 页起抖音回错误 4；别的请求照旧。"""
    real = client.http.handler

    def http(path, params):
        if path.endswith("/reply/list/"):
            if params["cursor"] == "0":
                return Resp.js({"status_code": 0, "has_more": True, "comment_info_list": first_page})
            return Resp.js({"status_code": 4, "status_msg": "啊哦，服务器打瞌睡了"})
        return real(path, params)
    client.http.handler = http


def test_owner_reply_on_an_earlier_page_is_never_sent_when_a_later_page_fails():
    from sph_reply.client import AlreadyReplied, RepliesUnreadable
    client, world, _ = make_client()
    world.comments[0]["reply_count"] = "12"
    comment = client.list_comments(ITEM)[0]
    _replies_then_failure(client, [World.sub_raw("@r/0", "谢谢喜欢", author=True)]
                          + [World.sub_raw(f"@r/{i}", "同问") for i in range(1, 10)])
    with pytest.raises(AlreadyReplied) as e:
        client.reply(ITEM, comment, "谢谢", person_checked=True)
    assert not isinstance(e.value, RepliesUnreadable) and "回复过" in str(e.value) and world.replies == []


def test_owner_reply_before_an_unreadable_entry_on_the_same_page_is_never_sent():
    from sph_reply.client import AlreadyReplied, RepliesUnreadable
    client, world, _ = make_client()
    world.comments[0]["reply_count"] = "2"
    comment = client.list_comments(ITEM)[0]
    bad = World.sub_raw("@r/2", "同问")
    del bad["is_author"]                                                # 认不出是不是号主 → 读失败
    _replies_then_failure(client, [World.sub_raw("@r/1", "谢谢喜欢", author=True), bad])
    with pytest.raises(AlreadyReplied) as e:
        client.reply(ITEM, comment, "谢谢", person_checked=True)
    assert not isinstance(e.value, RepliesUnreadable) and world.replies == []


def test_person_checked_still_needs_the_reply_count_baseline():
    client, world, _ = make_client()
    world.comments[0]["reply_count"] = "看不懂"                          # 没有基准：发了也核对不了
    with pytest.raises(ChannelsError, match="读不到这条评论现在的回复数") as e:
        client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢", person_checked=True)
    assert e.value.code is not None and world.replies == []


def test_new_comment_whose_replies_include_the_owner_is_skipped():
    client, world, _ = make_client()
    world.comments[0]["reply_count"] = "1"
    world.sub[CID1] = [World.sub_raw("@r/1", "谢谢喜欢", author=True)]
    store, c = Store(), cfg()
    service.sync(client, store, c, now=NOON)
    row = store.get(CID1)
    assert row["status"] == "skipped" and row["reason"] == "已经回复过"
    replies = json.loads(row["replies_json"])
    assert len(replies) == 1 and replies[0]["is_self"] is True          # 对话串存下来，页面看得到


def test_new_comment_with_replies_only_from_others_gets_a_draft():
    client, world, _ = make_client()
    world.comments[0]["reply_count"] = "1"
    world.sub[CID1] = [World.sub_raw("@r/1", "我也想知道")]
    store, c = Store(), cfg()
    service.sync(client, store, c, now=NOON)
    assert store.get(CID1)["status"] == "pending"
    service.draft(store, c, None, now=NOON)
    assert store.get(CID1)["status"] == "drafted"                       # 审核后发：还要人确认


def _flagged_from_before(store, client, world, c):
    """库里有一条旧版本留下的「看不到是谁回的」转人工（原因正好是旧那句），作品评论数没变。"""
    world.comments[0]["reply_count"] = "1"
    service.sync(client, store, c, now=NOON)
    assert store.transition(CID1, ("flagged",), "flagged", reason=service.REPLIED_ELSEWHERE_MSG)
    world.sub_calls.clear()


def test_flagged_comment_from_before_is_rechecked_and_then_left_alone():
    client, world, _ = make_client()
    store, c = Store(), cfg()
    _flagged_from_before(store, client, world, c)
    world.sub[CID1] = [World.sub_raw("@r/1", "我也想知道")]
    r = service.sync(client, store, c, now=NOON + 60)                  # 评论数没变，也要为它重拉
    assert r["fetched"] == 1 and store.get(CID1)["status"] == "pending" and r["revived"] == 1
    assert len(world.sub_calls) == 1
    assert service.sync(client, store, c, now=NOON + 120)["fetched"] == 0   # 判断过了，不再强制重拉


def test_flagged_comment_from_before_whose_owner_replied_is_closed():
    client, world, _ = make_client()
    store, c = Store(), cfg()
    _flagged_from_before(store, client, world, c)
    world.sub[CID1] = [World.sub_raw("@r/1", "谢谢喜欢", author=True)]
    service.sync(client, store, c, now=NOON + 60)
    assert store.get(CID1)["status"] == "skipped"


def test_recheck_that_fails_keeps_it_with_a_human_and_stops_forced_refetch():
    client, world, _ = make_client()
    store, c = Store(), cfg()
    _flagged_from_before(store, client, world, c)
    service.sync(client, store, c, now=NOON + 60)                      # 楼中楼还是读不了
    row = store.get(CID1)
    assert row["status"] == "flagged" and "打瞌睡" in row["reason"]
    assert service.sync(client, store, c, now=NOON + 120)["fetched"] == 0   # 不会每分钟都为它重拉


def test_reply_reads_per_sync_are_capped_and_the_rest_wait_for_the_next_sync():
    client, world, _ = make_client()
    world.comments = [World.raw(f"@c/{i}", f"第{i}条评论好看", str(NOON - 900 + i), "0", "1") for i in range(25)]
    for i in range(25):
        world.sub[f"@c/{i}"] = [World.sub_raw(f"@r/{i}", "同问")]
    store, c = Store(), cfg()
    service.sync(client, store, c, now=NOON)
    assert len(world.sub_calls) == service.REPLY_READS_PER_SYNC
    waiting = [x for x in store.all() if x["status"] == "flagged"]
    assert len(waiting) == 25 - service.REPLY_READS_PER_SYNC
    assert all(x["reason"] == service.REPLIED_ELSEWHERE_MSG for x in waiting)   # 还没读：旧说法，下次接着读
    service.sync(client, store, c, now=NOON + 60)
    assert not [x for x in store.all() if x["status"] == "flagged"]


# ---------------------------------------------------------------- 复审后补的

def test_list_replies_without_a_clear_is_author_is_an_error_and_the_comment_goes_to_a_human():
    client, world, _ = make_client()
    raw = World.sub_raw("@r/1", "同问")
    del raw["is_author"]
    world.sub[CID1] = [raw]
    with pytest.raises(ChannelsError) as e:                             # 认不出是不是号主：不能当成「都是别人回的」
        client.list_replies(CID1, 1)
    assert "is_author" in str(e.value)
    world.sub[CID1] = [{**World.sub_raw("@r/1", "同问"), "is_author": "false"}]
    with pytest.raises(ChannelsError):
        client.list_replies(CID1, 1)
    world.comments[0]["reply_count"] = "1"
    store, c = Store(), cfg()
    service.sync(client, store, c, now=NOON)
    row = store.get(CID1)
    assert row["status"] == "flagged" and "读不到是谁回的" in row["reason"]


def test_owner_reply_recognised_by_nickname_when_is_author_says_no():
    """号主用别的端（手机 App）回的，is_author 可能是 false：昵称和号主一样也算号主回过。"""
    from sph_reply.client import AlreadyReplied
    client, world, _ = make_client()
    mine = World.sub_raw("@r/1", "谢谢喜欢")
    mine["user_info"]["screen_name"] = "我的号"
    world.sub[CID1] = [mine]
    world.comments[0]["reply_count"] = "1"
    with pytest.raises(AlreadyReplied):
        client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢")
    assert world.replies == []
    store, c = Store(), cfg()
    service.sync(client, store, c, now=NOON)
    assert store.get(CID1)["status"] == "skipped"


def test_list_replies_without_has_more_or_with_too_few_is_an_error():
    client, world, _ = make_client()
    client.http.handler = lambda path, params: Resp.js(
        {"status_code": 0, "comment_info_list": [World.sub_raw("@r/1", "同问")]})
    with pytest.raises(ChannelsError) as e:                             # 不知道读完没有
        client.list_replies(CID1, 1)
    assert "has_more" in str(e.value)
    client.http.handler = world.http
    world.sub[CID1] = [World.sub_raw("@r/1", "同问")]
    with pytest.raises(ChannelsError) as e:                             # 回复数 2，只读到 1 条
        client.list_replies(CID1, 2)
    assert "只读到 1 条" in str(e.value)


def test_flagged_comment_whose_replies_were_deleted_is_rechecked():
    client, world, _ = make_client()
    store, c = Store(), cfg()
    _flagged_from_before(store, client, world, c)
    world.comments[0]["reply_count"] = "0"                              # 回复被删光了
    r = service.sync(client, store, c, now=NOON + 60)
    assert store.get(CID1)["status"] == "pending" and r["revived"] == 1 and world.sub_calls == []
    # 读过没读全的那句也一样（同步时这个作品被重拉到）
    store2 = Store()
    world.comments[0]["reply_count"] = "1"
    service.sync(client, store2, c, now=NOON)
    assert "读不到是谁回的" in store2.get(CID1)["reason"]
    world.comments[0]["reply_count"] = "0"
    service.sync(client, store2, c, now=NOON + 60, force=True)
    assert store2.get(CID1)["status"] == "pending"


def test_flagged_comment_the_platform_no_longer_returns_stops_forcing_refetch():
    client, world, _ = make_client()
    store, c = Store(), cfg()
    _flagged_from_before(store, client, world, c)
    world.comments[0] = World.raw("@cmt/other==", "后来的一条评论", str(NOON - 300), "0", "0")   # 评论数不变
    service.sync(client, store, c, now=NOON + 60)
    row = store.get(CID1)
    assert row["status"] == "flagged" and service.UNRETURNED_WHY in row["reason"]
    assert service.sync(client, store, c, now=NOON + 120)["fetched"] == 0


def test_reply_list_that_keeps_failing_stops_after_a_few_requests_and_does_not_force_refetch():
    client, world, _ = make_client()
    world.comments = [World.raw(f"@c/{i}", f"第{i}条评论好看", str(NOON - 900 + i), "0", "1") for i in range(25)]
    store, c = Store(), cfg()                                           # world.sub 空：每次都「打瞌睡」
    service.sync(client, store, c, now=NOON)
    # 每条先走接口、再在页面里试一次，所以按评论算
    assert len({p["comment_id"] for p in world.sub_calls}) == service.REPLY_FAILS_TO_STOP
    rows = store.all()
    assert len(rows) == 25 and all(x["status"] == "flagged" and "打瞌睡" in x["reason"] for x in rows)
    assert service.sync(client, store, c, now=NOON + 60)["fetched"] == 0


def test_retries_have_their_own_budget():
    client, world, _ = make_client()
    world.comments = [World.raw(f"@c/{i}", f"第{i}条评论好看", str(NOON - 900 + i), "0", "1") for i in range(6)]
    store, c = Store(), cfg()
    service.sync(client, store, c, now=NOON)                            # 6 条都读失败
    for i in range(6):
        world.sub[f"@c/{i}"] = [World.sub_raw(f"@r/{i}", "同问")]
    world.sub_calls.clear()
    service.sync(client, store, c, now=NOON + 60, force=True)
    assert len(world.sub_calls) == service.REPLY_RETRIES_PER_SYNC
    assert len([x for x in store.all() if x["status"] == "pending"]) == service.REPLY_RETRIES_PER_SYNC


def test_busy_browser_stops_reply_reads_for_this_sync():
    from sph_reply.client import BrowserBusyError
    client, world, _ = make_client()
    world.comments[0]["reply_count"] = "1"
    world.comments[1]["reply_count"] = "1"
    calls = []

    def busy(cid, count):
        calls.append(cid)
        raise BrowserBusyError("浏览器正忙")
    client.list_replies = busy
    store, c = Store(), cfg()
    service.sync(client, store, c, now=NOON)
    assert len(calls) == 1
    assert all(x["reason"] == service.REPLIED_ELSEWHERE_MSG for x in store.all())   # 没读：下次接着读


def test_recheck_keeps_a_draft_a_person_already_wrote():
    client, world, _ = make_client()
    store, c = Store(), cfg()
    _flagged_from_before(store, client, world, c)
    assert store.transition(CID1, ("flagged",), "flagged", draft="我亲手写的回复")
    world.sub[CID1] = [World.sub_raw("@r/1", "我也想知道")]
    service.sync(client, store, c, now=NOON + 60)
    row = store.get(CID1)
    assert row["status"] == "drafted" and row["draft"] == "我亲手写的回复"
    service.draft(store, c, None, now=NOON + 60)
    assert store.get(CID1)["draft"] == "我亲手写的回复"


def test_thread_read_once_is_not_wiped_by_later_syncs():
    client, world, _ = make_client()
    world.comments[0]["reply_count"] = "1"
    world.sub[CID1] = [World.sub_raw("@r/1", "我也想知道")]
    store, c = Store(), cfg()
    service.sync(client, store, c, now=NOON)
    world.sub_calls.clear()
    service.sync(client, store, c, now=NOON + 60, force=True)           # 评论列表不带楼中楼，这次也不读
    assert world.sub_calls == []
    replies = json.loads(store.get(CID1)["replies_json"])
    assert [r["content"] for r in replies] == ["我也想知道"]


def test_login_lost_while_reading_replies_stops_the_sync():
    client, world, _ = make_client()
    world.comments[0]["reply_count"] = "1"
    plain = world.http

    def http(path, params):
        if path.endswith("/reply/list/"):
            return Resp.js({"status_code": 8, "status_msg": "用户未登录"})
        return plain(path, params)
    client.http.handler = http
    with pytest.raises(AuthExpired):
        service.sync(client, Store(), cfg(), now=NOON)


# ---------------------------------------------------------------- 第二次复审后补的

def test_missing_reply_count_is_unknown_not_zero():
    raw = World.raw(CID1, "好看", str(NOON), "0", "0")
    del raw["reply_count"]
    assert map_comment(raw)["replyCount"] is None
    assert map_comment({**raw, "reply_count": "abc"})["replyCount"] is None
    assert map_comment({**raw, "reply_count": "2"})["replyCount"] == 2


def test_new_comment_without_a_reply_count_goes_to_a_human_and_is_never_sent():
    client, world, _ = make_client()
    del world.comments[0]["reply_count"]
    store, c = Store(), cfg()
    service.sync(client, store, c, now=NOON)
    row = store.get(CID1)
    assert row["status"] == "flagged" and row["reason"] == service.unknown_count_msg("douyin")
    with pytest.raises(ChannelsError) as e:                             # 发送前也读不到回复数：当没有基准，不发
        client.reply(ITEM, client.list_comments(ITEM)[0], "谢谢")
    assert e.value.code is not None and world.replies == []


def test_flagged_comment_is_not_reopened_when_the_reply_count_goes_missing():
    """号主回过的旧转人工评论：某次评论列表不给回复数，不能当成 0 重新打开（会被拟稿、发出去）。"""
    client, world, _ = make_client()
    store, c = Store(), cfg()
    _flagged_from_before(store, client, world, c)
    world.sub[CID1] = [World.sub_raw("@r/1", "谢谢喜欢", author=True)]
    del world.comments[0]["reply_count"]
    r = service.sync(client, store, c, now=NOON + 60)
    assert store.get(CID1)["status"] == "flagged" and r["revived"] == 0 and world.sub_calls == []
    world.comments[0]["reply_count"] = "1"                              # 回复数又给了：照常读楼中楼判断
    service.sync(client, store, c, now=NOON + 120, force=True)
    assert store.get(CID1)["status"] == "skipped"


def test_unknown_count_comment_is_judged_once_the_count_comes_back():
    client, world, _ = make_client()
    del world.comments[0]["reply_count"]
    store, c = Store(), cfg()
    service.sync(client, store, c, now=NOON)
    world.comments[0]["reply_count"] = "1"
    world.sub[CID1] = [World.sub_raw("@r/1", "同问")]
    service.sync(client, store, c, now=NOON + 60, force=True)
    assert store.get(CID1)["status"] == "pending"


def test_one_comment_that_cannot_be_read_fully_does_not_stop_reading_the_others():
    client, world, _ = make_client()
    world.comments = [World.raw(f"@c/{i}", f"第{i}条评论好看", str(NOON - 900 + i), "0", "2") for i in range(4)]
    for i in range(3):                                                  # 前 3 条：回复数 2，楼中楼只给 1 条
        world.sub[f"@c/{i}"] = [World.sub_raw(f"@r/{i}", "同问")]
    world.sub["@c/3"] = [World.sub_raw("@r/3a", "同问"), World.sub_raw("@r/3b", "我也是")]
    store, c = Store(), cfg()
    service.sync(client, store, c, now=NOON)
    assert len({p["comment_id"] for p in world.sub_calls}) == 4
    assert store.get("@c/3")["status"] == "pending"
    assert all("只读到 1 条" in store.get(f"@c/{i}")["reason"] for i in range(3))


def test_list_replies_entry_without_comment_id_or_not_a_dict_is_an_error():
    client, world, _ = make_client()
    raw = World.sub_raw("@r/1", "谢谢喜欢", author=True)
    raw["comment_id"] = ""
    world.sub[CID1] = [raw]
    with pytest.raises(ChannelsError):                                  # 跳过的那条可能正是号主回的
        client.list_replies(CID1, 0)
    world.sub[CID1] = ["看不懂"]
    with pytest.raises(ChannelsError):
        client.list_replies(CID1, 0)


def test_unexpected_error_while_reading_replies_goes_to_a_human_and_is_logged(caplog):
    client, world, _ = make_client()
    world.comments[0]["reply_count"] = "1"

    def broken(cid, count):
        raise TypeError("坏数据")
    client.list_replies = broken
    store = Store()
    with caplog.at_level("WARNING"):
        service.sync(client, store, cfg(), now=NOON)
    row = store.get(CID1)
    assert row["status"] == "flagged" and "读取失败：TypeError" in row["reason"]
    assert any("TypeError" in m for m in caplog.messages)


def test_recheck_keeps_a_draft_saved_while_replies_were_being_read():
    client, world, _ = make_client()
    store, c = Store(), cfg()
    _flagged_from_before(store, client, world, c)
    world.sub[CID1] = [World.sub_raw("@r/1", "我也想知道")]
    real = client.list_replies

    def read_while_person_saves(cid, count):
        store.transition(CID1, ("flagged",), "flagged", draft="刚存的稿")     # 读楼中楼这几秒里人存了稿
        return real(cid, count)
    client.list_replies = read_while_person_saves
    service.sync(client, store, c, now=NOON + 60)
    row = store.get(CID1)
    assert row["status"] == "drafted" and row["draft"] == "刚存的稿"



def test_negative_reply_count_is_unknown():
    assert D.reply_count_of("-1") is None and D.reply_count_of(True) is None and D.reply_count_of("0") == 0


def test_flagged_comment_whose_count_goes_missing_stops_forcing_refetch():
    client, world, _ = make_client()
    store, c = Store(), cfg()
    _flagged_from_before(store, client, world, c)
    del world.comments[0]["reply_count"]
    service.sync(client, store, c, now=NOON + 60)
    row = store.get(CID1)
    assert row["status"] == "flagged" and row["reason"] == service.unknown_count_msg("douyin")
    assert service.sync(client, store, c, now=NOON + 120)["fetched"] == 0   # 原因变了，不再每次重拉


def test_unknown_reply_count_only_matters_on_platforms_that_cannot_read_threads():
    comment = {"commentId": "c1", "commentNickname": "粉丝", "username": "u1", "commentContent": "拍得真好看呀",
               "commentCreatetime": NOON - 60, "levelTwoComment": [], "replyCount": None}
    kw = dict(nick="我的号", user="UID-SELF", strict=False, now=NOON)
    assert service.classify_comment(cfg(), comment, platform="channels", **kw)[0] == "pending"
    assert service.classify_comment(cfg(), comment, platform="douyin", **kw) == (
        "flagged", service.unknown_count_msg("douyin"))


def test_list_replies_pages_by_offset_when_the_response_has_no_cursor():
    """页面的翻页：offset 每次加 10，has_more 看回应（回应里没有 cursor 也照样翻）。"""
    client, world, _ = make_client()
    pages = []

    def http(path, params):
        pages.append(params["cursor"])
        n = len(pages)
        items = [World.sub_raw(f"@r/{n}-{i}", "同问") for i in range(10 if n == 1 else 3)]
        return Resp.js({"status_code": 0, "has_more": n == 1, "comment_info_list": items})
    client.http.handler = http
    assert len(client.list_replies(CID1, 13)) == 13
    assert pages == ["0", "10"]
