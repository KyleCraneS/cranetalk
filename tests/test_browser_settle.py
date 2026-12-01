"""Page.capture 的 settle、late 标记和 wheel_capture：假的 CDP 服务，不真的起浏览器。"""
from __future__ import annotations

import base64
import threading
import time

from test_browser import fake, make_pool, prof  # noqa: F401  （fake 是 fixture）

POSTS = "/aweme/v1/web/aweme/post/"
URL = "https://www.douyin.com" + POSTS + "?cursor="


def req(rid, n=0):
    return {"method": "Network.requestWillBeSent", "sessionId": "S1",
            "params": {"requestId": rid, "request": {"url": URL + str(n), "method": "GET"}}}


def resp(rid, n=0):
    return {"method": "Network.responseReceived", "sessionId": "S1",
            "params": {"requestId": rid, "response": {"url": URL + str(n), "status": 200}}}


def done(rid):
    return {"method": "Network.loadingFinished", "sessionId": "S1", "params": {"requestId": rid}}


def body_of(p):
    return {"body": base64.b64encode(f"{{\"page\": \"{p['requestId']}\"}}".encode()).decode(), "base64Encoded": True}


def later(fake, delay, *events):
    """过 delay 秒再推这些事件（模拟页面隔一会儿才发下一批请求）。"""
    def go():
        time.sleep(delay)
        for e in events:
            fake.push(e)
    t = threading.Thread(target=go, daemon=True)
    t.start()
    return t


def first_page(fake):
    fake.results["Page.navigate"] = {"frameId": "F1"}
    fake.events["Page.navigate"] = [req("R1", 1), resp("R1", 1), done("R1")]
    fake.results["Network.getResponseBody"] = body_of


def test_settle_zero_returns_after_the_first_response_as_before(tmp_path, fake):
    first_page(fake)
    pool, _ = make_pool(tmp_path, fake, call_timeout=5)
    try:
        with pool.page("acct-1", prof(pool, "p1")) as page:
            t = later(fake, 0.8, req("R2", 2), resp("R2", 2), done("R2"))
            t0 = time.monotonic()
            hits = page.capture("https://www.douyin.com/user/x", [POSTS], wait_seconds=8)
            assert time.monotonic() - t0 < 0.7
            assert [h["text"] for h in hits] == ['{"page": "R1"}']
            t.join()
    finally:
        pool.stop()


def test_settle_collects_the_responses_the_page_sends_a_moment_later(tmp_path, fake):
    """页面一口气发好几个同一路径的请求：第一个收完不收工，等到安静 settle 秒，后面的都读回来。"""
    first_page(fake)
    pool, _ = make_pool(tmp_path, fake, call_timeout=5)
    try:
        with pool.page("acct-1", prof(pool, "p1")) as page:
            t = later(fake, 0.6, req("R2", 2), resp("R2", 2), done("R2"), req("R3", 3), resp("R3", 3), done("R3"))
            t0 = time.monotonic()
            hits = page.capture("https://www.douyin.com/user/x", [POSTS], wait_seconds=8, settle=1.0)
            took = time.monotonic() - t0
            assert [h["text"] for h in hits] == ['{"page": "R1"}', '{"page": "R2"}', '{"page": "R3"}']
            assert all("late" not in h for h in hits)
            assert 1.5 < took < 5                                # 最后一个动静之后又安静了 1 秒才返回，不死等 wait_seconds
            t.join()
    finally:
        pool.stop()


def test_settle_waits_for_a_request_still_in_flight(tmp_path, fake):
    first_page(fake)
    pool, _ = make_pool(tmp_path, fake, call_timeout=5)
    try:
        with pool.page("acct-1", prof(pool, "p1")) as page:
            fake.push  # noqa: B018
            t = later(fake, 0.3, req("R2", 2))                       # 发出了
            t2 = later(fake, 2.0, resp("R2", 2), done("R2"))         # 2 秒后才收完：比 settle（0.5）长，也要等
            hits = page.capture("https://www.douyin.com/user/x", [POSTS], wait_seconds=8, settle=0.5)
            assert [h["text"] for h in hits] == ['{"page": "R1"}', '{"page": "R2"}']
            t.join()
            t2.join()
    finally:
        pool.stop()


def test_response_that_started_before_recording_is_flagged_late_with_settle(tmp_path, fake):
    """录制开始前就在途的响应（没见过它的 requestWillBeSent）：Chrome 没缓存正文——标 late，不当成空 JSON；不去读它。"""
    fake.results["Page.navigate"] = {"frameId": "F1"}
    fake.events["Page.navigate"] = [req("R1", 1), resp("R1", 1), done("R1"), resp("L1", 2), done("L1")]
    fake.results["Network.getResponseBody"] = body_of
    pool, _ = make_pool(tmp_path, fake, call_timeout=5)
    try:
        with pool.page("acct-1", prof(pool, "p1")) as page:
            hits = page.capture("https://www.douyin.com/user/x", [POSTS], wait_seconds=6, settle=0.5)
        assert [(h.get("late", False), h["text"]) for h in hits] == [(False, '{"page": "R1"}'), (True, "")]
        asked = [m["params"]["requestId"] for m in fake.received if m["method"] == "Network.getResponseBody"]
        assert asked == ["R1"]
    finally:
        pool.stop()


def test_without_settle_a_response_without_its_request_is_not_flagged(tmp_path, fake):
    """旧用法（settle=0）不变：没见过请求的响应也照旧去读正文，条目没有 late 键。"""
    fake.results["Page.navigate"] = {"frameId": "F1"}
    fake.events["Page.navigate"] = [resp("R9", 1), done("R9")]
    fake.results["Network.getResponseBody"] = body_of
    pool, _ = make_pool(tmp_path, fake, call_timeout=5)
    try:
        with pool.page("acct-1", prof(pool, "p1")) as page:
            hits = page.capture("https://www.douyin.com/user/x", [POSTS], wait_seconds=4)
        assert hits == [{"url": URL + "1", "status": 200, "text": '{"page": "R9"}'}]
    finally:
        pool.stop()


def test_wheel_capture_sends_a_real_mouse_wheel_event_and_records_the_pages_requests(tmp_path, fake):
    fake.results["Input.dispatchMouseEvent"] = {}
    fake.events["Input.dispatchMouseEvent"] = [req("W1", 5), resp("W1", 5), done("W1")]
    fake.results["Network.getResponseBody"] = body_of
    pool, _ = make_pool(tmp_path, fake, call_timeout=5)
    try:
        with pool.page("acct-1", prof(pool, "p1")) as page:
            hits = page.wheel_capture(700, 450, 900, [POSTS], wait_seconds=4, settle=0.3)
        assert [h["text"] for h in hits] == ['{"page": "W1"}']
        sent = [m for m in fake.received if m["method"] == "Input.dispatchMouseEvent"]
        assert len(sent) == 1 and sent[0]["params"] == {"type": "mouseWheel", "x": 700.0, "y": 450.0,
                                                         "deltaX": 0, "deltaY": 900.0}
        methods = [m["method"] for m in fake.received]
        assert "Runtime.evaluate" not in methods                    # 只发输入事件，不在页面里自己发请求
        assert methods.index("Network.enable") < methods.index("Input.dispatchMouseEvent") < methods.index("Network.disable")
    finally:
        pool.stop()
