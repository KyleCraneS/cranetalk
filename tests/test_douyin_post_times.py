"""抖音作品补发布时间：库里掉出「最新 20 条」的作品，低频往后翻作品列表把发布时间补上。

设计 docs/superpowers/specs/2026-11-18-douyin-post-time-backfill-design.md。全部用假的 HTTP，绝不联网。
"""
from __future__ import annotations

import calendar
import copy

import pytest

from sph_reply import service
from sph_reply.client import AuthExpired, RiskControl
from sph_reply.config import load_config
from sph_reply.platforms import douyin as D
from sph_reply.platforms.douyin import DouyinClient
from sph_reply.store import Store

from test_douyin import STATE, FakeHttp, Resp

OLD = "发布于2024年04月08日 09:45"
OLD_TS = calendar.timegm((2024, 4, 8, 1, 45, 0))           # 东八区 09:45


def item(eid: str, when: str = OLD) -> dict:
    return {"item_id": eid, "item_id_plain": "7" + str(abs(hash(eid)))[:18], "create_time": when,
            "comment_count": 0, "title": ""}


class Works:
    """假的作品列表：pages[i] 是第 i 页（cursor ""、"c1"、"c2"…）。fail_at：那一页回错误码 status。"""

    def __init__(self, pages: list[list[dict]]):
        self.pages, self.calls = pages, []
        self.fail_at: int | None = None
        self.status, self.msg = 2190008, "busy"

    def http(self, path: str, params: dict):
        assert path == D.ITEM_LIST and params["aid"] == D.AID
        cur = params.get("cursor", "")
        self.calls.append(cur)
        i = 0 if cur == "" else int(cur[1:])
        if self.fail_at == i:
            return Resp.js({"status_code": self.status, "status_msg": self.msg})
        nxt = i + 1
        return Resp.js({"status_code": 0, "item_info_list": self.pages[i], "cursor": f"c{nxt}",
                        "has_more": nxt < len(self.pages)})


class NoBrowser:
    """补时间只走 HTTP：一开浏览器就失败。"""

    def page(self, *a, **kw):
        raise AssertionError("补发布时间不该开浏览器")


def client_for(works: Works, now: list[float], sleeps: list[float] | None = None, pool=None) -> DouyinClient:
    c = DouyinClient(pool if pool is not None else NoBrowser(), http=FakeHttp(works.http), clock=lambda: now[0],
                     sleep=(sleeps.append if sleeps is not None else (lambda s: None)))
    c.import_session(copy.deepcopy(STATE))
    return c


# ---------------------------------------------------------------- 客户端

def test_finds_old_posts_on_later_pages_over_http_only():
    works, now, sleeps = Works([[item("A", "发布于2026年11月18日 16:54")], [item("B")]]), [1000.0], []
    c = client_for(works, now, sleeps)
    assert c.backfill_post_times({"B"}) == {"B": OLD_TS}
    assert works.calls == ["", "c1"]
    assert sleeps == [D.BACKFILL_GAP]                           # 页间停一下


def test_nothing_missing_means_no_request():
    works, now = Works([[item("A")]]), [1000.0]
    c = client_for(works, now)
    assert c.backfill_post_times(set()) == {} and works.calls == []


def test_a_pass_is_split_into_capped_runs_and_resumes_where_it_stopped():
    pages = [[item(f"X{i}")] for i in range(D.BACKFILL_PAGES + 2)]
    last = f"X{len(pages) - 1}"
    works, now = Works(pages), [1000.0]
    c = client_for(works, now)
    assert c.backfill_post_times({last}) == {}
    assert len(works.calls) == D.BACKFILL_PAGES                 # 一次最多翻这么多页
    now[0] += 60
    assert c.backfill_post_times({last}) == {} and len(works.calls) == D.BACKFILL_PAGES   # 十分钟内不接着翻
    now[0] += D.BACKFILL_CONTINUE
    assert c.backfill_post_times({last}) == {last: OLD_TS}
    assert works.calls[D.BACKFILL_PAGES] == f"c{D.BACKFILL_PAGES}"   # 从上次停的位置接着翻，不从头
    n = len(works.calls)
    now[0] += D.BACKFILL_CONTINUE
    assert c.backfill_post_times({"X0"}) == {} and len(works.calls) == n    # 一趟完了：六小时后才开下一趟
    now[0] += D.BACKFILL_EVERY
    assert c.backfill_post_times({"X0"}) == {"X0": OLD_TS} and works.calls[n] == ""
    assert len(works.calls) == n + 1                            # 第一页就找齐：这一趟到此为止


def test_posts_missing_from_a_whole_pass_are_not_searched_again():
    works, now = Works([[item("A")], [item("B")]]), [1000.0]
    c = client_for(works, now)
    assert c.backfill_post_times({"GONE"}) == {}                # 翻到最后一页也没有：被删了或拿不到
    n = len(works.calls)
    now[0] += D.BACKFILL_EVERY
    assert c.backfill_post_times({"GONE"}) == {} and len(works.calls) == n


def test_a_post_whose_time_cannot_be_read_is_not_searched_again():
    works, now = Works([[item("A"), item("ODD", "<看不懂>")]]), [1000.0]
    c = client_for(works, now)
    assert c.backfill_post_times({"ODD"}) == {}
    n = len(works.calls)
    now[0] += D.BACKFILL_EVERY
    assert c.backfill_post_times({"ODD"}) == {} and len(works.calls) == n


def test_a_post_that_went_missing_mid_pass_is_not_given_up_at_the_end_of_that_pass():
    pages = [[item(f"X{i}")] for i in range(D.BACKFILL_PAGES + 1)]
    works, now = Works(pages), [1000.0]
    c = client_for(works, now)
    c.backfill_post_times({"X9"})                               # 这一趟开始时只找 X9（不存在）
    now[0] += D.BACKFILL_CONTINUE
    c.backfill_post_times({"X9", "X0"})                         # X0 是这一趟中途才要找的：在已经翻过的页里
    n = len(works.calls)
    now[0] += D.BACKFILL_EVERY
    assert c.backfill_post_times({"X9", "X0"}) == {"X0": OLD_TS}   # 下一趟还找它；X9 已经不找了
    assert works.calls[n] == ""


def test_a_read_error_keeps_the_position_and_retries_after_half_an_hour():
    pages = [[item(f"X{i}")] for i in range(3)]
    works, now = Works(pages), [1000.0]
    works.fail_at = 1
    c = client_for(works, now)
    assert c.backfill_post_times({"X2"}) == {} and works.calls == ["", "c1"]
    works.fail_at = None
    now[0] += D.BACKFILL_CONTINUE
    assert c.backfill_post_times({"X2"}) == {} and works.calls == ["", "c1"]     # 半小时内不再试
    now[0] += D.BACKFILL_RETRY
    assert c.backfill_post_times({"X2"}) == {"X2": OLD_TS}
    assert works.calls[2] == "c1"                               # 从出错的那一页接着翻


def http_only(works: Works, now: list[float]) -> DouyinClient:
    """没有浏览器的客户端：登录失效时没法用浏览器自救，直接往外抛。"""
    c = DouyinClient(None, http=FakeHttp(works.http), clock=lambda: now[0], sleep=lambda s: None)
    c.import_session(copy.deepcopy(STATE))
    return c


@pytest.mark.parametrize("status,msg,error,wait", [(8, "", AuthExpired, D.BACKFILL_RETRY),
                                                    (1, "verify_required", RiskControl, D.BACKFILL_EVERY)])
def test_login_lost_or_verify_is_raised_and_waits(status, msg, error, wait):
    """登录失效、要验证和别的读一样往外抛（登录失效时 _get 有浏览器会先自救一次）。之后登录失效隔半小时、
    要验证隔六小时才再翻（平台已经要求验证，别反复去撞）。"""
    works, now = Works([[item("A")]]), [1000.0]
    works.fail_at, works.status, works.msg = 0, status, msg
    c = http_only(works, now)
    with pytest.raises(error):
        c.backfill_post_times({"B"})
    works.fail_at = None
    now[0] += wait - 1
    assert c.backfill_post_times({"B"}) == {} and works.calls == [""]
    now[0] += 1
    c.backfill_post_times({"B"})
    assert works.calls == ["", ""]


def test_times_found_before_an_error_in_the_same_run_are_found_again_next_time():
    k = D.BACKFILL_PAGES
    works, now = Works([[item(f"X{i}")] for i in range(k)] + [[item("B")], [item("C")], [item("D")]]), [1000.0]
    c = http_only(works, now)
    assert c.backfill_post_times({"B", "C"}) == {}              # 第一次只翻到 X 那几页
    works.fail_at, works.status = k + 1, 8
    now[0] += D.BACKFILL_CONTINUE
    with pytest.raises(AuthExpired):
        c.backfill_post_times({"B", "C"})                       # 接着翻：B 找到了，还没交出去就掉线
    works.fail_at = None
    now[0] += D.BACKFILL_RETRY
    assert c.backfill_post_times({"B", "C"}) == {"B": OLD_TS, "C": OLD_TS}
    assert works.calls[k:] == [f"c{k}", f"c{k + 1}"] * 2       # 出错之后从那次开始的位置重翻


# ---------------------------------------------------------------- 写库

def put(store: Store, eid: str, create_time: int) -> None:
    store.upsert_post(eid, title="t", cover_url="", create_time=create_time, comment_count=0, read_count=0,
                      like_count=0, fav_count=0, forward_count=0, now=1)


def test_set_post_create_time_only_fills_existing_rows_that_are_still_zero():
    store = Store()
    put(store, "A", 0)
    put(store, "B", 123)
    store.set_post_create_time("A", 500)
    store.set_post_create_time("B", 999)                        # 已经有时间的不改
    store.set_post_create_time("C", 1)                          # 库里没有的不新增
    posts = store.post_map()
    assert posts["A"]["create_time"] == 500 and posts["B"]["create_time"] == 123 and "C" not in posts


# ---------------------------------------------------------------- 同步

class FakeDouyin:
    platform = "douyin"
    nickname = "我的号"
    finder_username = ""

    def __init__(self, found=None, error=None):
        self.found, self.error, self.asked = found or {}, error, []

    def list_posts(self, page_size=20):
        return [{"exportId": "NEW", "createTime": 0, "commentCount": 0, "desc": {"description": "新", "media": []}}]

    def list_comments(self, export_id):
        raise AssertionError("评论数是 0，不该读评论")

    def reply(self, export_id, comment, content):
        raise AssertionError("同步不发回复")

    def backfill_post_times(self, missing):
        self.asked.append(set(missing))
        if self.error is not None:
            raise self.error
        return dict(self.found)


def synced_store() -> Store:
    store = Store()
    put(store, "NEW", 0)                # 还在这轮最新作品里：这轮同步自己会写时间，不找
    put(store, "OLD", 0)                # 掉出最新 20 条、还没有发布时间
    put(store, "DATED", 777)            # 掉出去了但已经有时间
    return store


def test_sync_asks_for_posts_outside_the_latest_list_and_fills_their_times():
    store = synced_store()
    client = FakeDouyin(found={"OLD": OLD_TS, "STRANGER": 5})
    service.sync(client, store, load_config(), now=2000)
    assert client.asked == [{"OLD"}]                            # 这轮列表里的 NEW、已经有时间的 DATED 都不找
    posts = store.post_map()
    assert posts["OLD"]["create_time"] == OLD_TS and posts["DATED"]["create_time"] == 777
    assert "STRANGER" not in posts                              # 不新增作品
    assert posts["OLD"]["checked_count"] is None                # 不动「拉到第几条」


def test_sync_skips_backfill_without_the_lease_or_when_nothing_is_missing():
    store = synced_store()
    client = FakeDouyin(found={"OLD": OLD_TS})
    service.sync(client, store, load_config(), now=2000, can_write=lambda: False)
    assert client.asked == []
    store2 = Store()
    put(store2, "DATED", 777)
    client2 = FakeDouyin()
    service.sync(client2, store2, load_config(), now=2000)
    assert client2.asked == []


@pytest.mark.parametrize("error", [ValueError("bug"), AuthExpired("掉线"), RiskControl("要验证")])
def test_a_backfill_error_never_fails_the_sync(error):
    """补时间出什么错都不让这轮同步失败：同步一抛异常，引擎就不做这轮的收尾（存评论图片、记没拉到的作品、拟稿）。
    真掉线或要验证时，下一轮读作品列表照样会报出来。"""
    store = synced_store()
    result = service.sync(FakeDouyin(error=error), store, load_config(), now=2000)
    assert result["error"] == "" and result["posts"] == 1 and result["failed"] == []
    posts = store.post_map()
    assert posts["OLD"]["create_time"] == 0 and posts["NEW"]["checked_count"] == 0   # 这轮的作品照常写进库
    warned = [e for e in store.events() if "补作品发布时间" in e["message"]]
    if isinstance(error, RiskControl):                          # 只在补时间时要验证：给使用者看得到的事件
        assert len(warned) == 1 and warned[0]["level"] == "warn" and "要求验证" in warned[0]["message"]
    else:
        assert warned == []                                     # 别的错误只记程序日志
