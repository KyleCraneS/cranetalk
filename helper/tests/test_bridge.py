import asyncio

import pytest

from sph_helper.bridge import PageBridge, PageError, PageTimeout


async def test_call_roundtrip():
    b = PageBridge()
    task = asyncio.create_task(b.call("ping", {"a": 1}))
    await asyncio.sleep(0)
    cmd = b.poll()
    assert cmd["action"] == "ping" and cmd["a"] == 1 and cmd["id"]
    assert b.poll() == {"action": "noop"}
    b.deliver({"id": cmd["id"], "ok": True, "data": {"x": 1}})
    assert await task == {"x": 1}


async def test_call_timeout():
    b = PageBridge()
    with pytest.raises(PageTimeout):
        await b.call("ping", {}, timeout=0.05)


async def test_page_error():
    b = PageBridge()
    task = asyncio.create_task(b.call("ping", {}))
    await asyncio.sleep(0)
    cmd = b.poll()
    b.deliver({"id": cmd["id"], "ok": False, "error": "页面坏了"})
    with pytest.raises(PageError, match="页面坏了"):
        await task


async def test_unknown_result_ignored():
    b = PageBridge()
    b.deliver({"id": "nope", "ok": True, "data": {}})
    b.deliver({"ok": True})
    b.deliver("junk")  # type: ignore[arg-type]


def test_page_ready_window():
    now = [100.0]
    b = PageBridge(clock=lambda: now[0])
    assert b.page_ready is False
    b.poll()
    assert b.page_ready is True
    now[0] += 89                                       # 页面在后台时计时器被降频，90 秒内有轮询都算开着
    assert b.page_ready is True
    now[0] += 2
    assert b.page_ready is False


def test_note_page():
    b = PageBridge()
    b.note_page({"url": "x"})
    assert b.self_info == {"url": "x"}


def test_note_page_keeps_known_identity():
    # 后打开的窗口先发一条不带身份的 hello，不能把已知身份清掉（平台靠它判断能不能派评论）
    b = PageBridge()
    b.note_page({"href": "/home", "username": "v2_me", "nickname": "我"})
    b.note_page({"href": "/profile", "ua": "x"})
    assert b.self_info == {"href": "/profile", "ua": "x", "username": "v2_me", "nickname": "我"}
    b.note_page({"href": "/feed", "username": "", "nickname": None})
    assert b.self_info["username"] == "v2_me" and b.self_info["nickname"] == "我"
    b.note_page({"href": "/feed", "username": "v2_other", "nickname": "别人"})
    assert b.self_info["username"] == "v2_other" and b.self_info["nickname"] == "别人"


# ---- 按窗口能力领命令 ----

async def _queued(b, action, params=None, **kw):
    task = asyncio.create_task(b.call(action, params or {}, **kw))
    await asyncio.sleep(0)
    return task


async def test_poller_without_capability_gets_next_plain_command():
    b = PageBridge()
    post = await _queued(b, "post_comment")
    ping = await _queued(b, "user_videos", {"username": "u"})
    first = b.poll()                                   # 博主主页窗口：没有评论区上下文
    assert first["action"] == "user_videos"            # 队首的发评论挡不住后面的普通命令
    assert b.poll({"blogger"}) == {"action": "noop"}
    got = b.poll({"comment", "blogger"})
    assert got["action"] == "post_comment"
    b.deliver({"id": first["id"], "ok": True, "data": {"videos": []}})
    b.deliver({"id": got["id"], "ok": True, "data": {"sent": True}})
    assert await ping == {"videos": []} and await post == {"sent": True}


@pytest.mark.parametrize("action,caps", [("post_comment", {"comment"}), ("verify_comment", {"comment"}),
                                         ("search", {"blogger"}), ("self", set()), ("user_videos", set()),
                                         ("hot_comments", {"comment"}), ("post_media", {"comment"})])
async def test_capability_needed_per_action(action, caps):
    b = PageBridge()
    task = await _queued(b, action)
    if caps:
        assert b.poll(set()) == {"action": "noop"}
    cmd = b.poll(caps)
    assert cmd["action"] == action
    b.deliver({"id": cmd["id"], "ok": True, "data": {}})
    assert await task == {}


async def test_unclaimed_post_comment_is_withdrawn_as_not_sent():
    b = PageBridge(claim_seconds=0.05)
    task = await _queued(b, "post_comment", {"content": "x"}, timeout=90)
    assert b.poll({"blogger"}) == {"action": "noop"}
    with pytest.raises(PageError) as e:
        await task
    assert e.value.not_sent is True
    assert str(e.value) == "还没有打开过视频评论区的窗口：请在电脑微信里打开任意一个视频的评论区"
    assert not any(w in str(e.value) for w in ("频繁", "受限", "限制", "风险"))
    assert b.poll({"comment", "blogger"}) == {"action": "noop"}     # 撤回之后谁也领不到，不会迟到执行


@pytest.mark.parametrize("action,text", [
    ("verify_comment", "还没有打开过视频评论区的窗口"),
    ("search", "没有找到打开着的博主主页：请在电脑微信里打开博主主页后再点一次"),
    ("hot_comments", "还没有打开过视频评论区的窗口"),
    ("post_media", "还没有打开过视频评论区的窗口"),
])
async def test_unclaimed_read_commands_fail_plainly(action, text):
    b = PageBridge(claim_seconds=0.05)
    task = await _queued(b, action)
    with pytest.raises(PageError) as e:
        await task
    assert text in str(e.value) and e.value.not_sent is False
    assert not isinstance(e.value, PageTimeout)
    assert b.poll({"comment", "blogger"}) == {"action": "noop"}


async def test_claimed_command_keeps_waiting_past_claim_window():
    b = PageBridge(claim_seconds=0.05)
    task = await _queued(b, "post_comment", timeout=5)
    cmd = b.poll({"comment"})
    await asyncio.sleep(0.1)                           # 领走之后页面慢慢执行，超过领取期限也照等
    assert not task.done()
    b.deliver({"id": cmd["id"], "ok": True, "data": {"sent": True}})
    assert await task == {"sent": True}


async def test_plain_commands_are_not_withdrawn():
    b = PageBridge(claim_seconds=0.01)
    task = await _queued(b, "self", timeout=5)
    await asyncio.sleep(0.05)
    cmd = b.poll()
    assert cmd["action"] == "self"
    b.deliver({"id": cmd["id"], "ok": True, "data": {"username": "u"}})
    assert await task == {"username": "u"}


async def test_unclaimed_withdraw_respects_overall_timeout():
    b = PageBridge(claim_seconds=10)
    task = await _queued(b, "post_comment", timeout=0.05)
    with pytest.raises(PageError) as e:                # 总超时比领取期限短：照样撤回并明确「没发出」
        await task
    assert e.value.not_sent is True
    assert b.poll({"comment"}) == {"action": "noop"}


def test_claim_window_constant():
    from sph_helper import bridge
    # 页面不可见时计时器会被降频（spec §5：单条命令容忍 60 秒），领取窗口要扛得住
    assert bridge.CLAIM_SECONDS == 60 and PageBridge().claim_seconds == 60
    assert bridge.PAGE_READY_SECONDS == 90


async def test_cancelled_call_leaves_no_queued_command():
    b = PageBridge()
    task = asyncio.create_task(b.call("ping", {}))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert b.poll() == {"action": "noop"}


async def test_timeout_leaves_no_queued_command():
    b = PageBridge()
    with pytest.raises(PageTimeout):
        await b.call("ping", {}, timeout=0.01)
    assert b.poll() == {"action": "noop"}


async def test_page_error_carries_not_sent():
    b = PageBridge()
    for result, expected in (({"ok": False, "error": "没发出", "sent": False}, True),
                             ({"ok": False, "error": "不清楚"}, False)):
        task = asyncio.create_task(b.call("post_comment", {}))
        await asyncio.sleep(0)
        cmd = b.poll({"comment"})                      # 发评论只交给有评论区上下文的窗口
        b.deliver({"id": cmd["id"], **result})
        with pytest.raises(PageError) as e:
            await task
        assert e.value.not_sent is expected


def test_comment_ready_tracks_windows_with_comment_area():
    from sph_helper.bridge import PAGE_READY_SECONDS
    now = [100.0]
    b = PageBridge(clock=lambda: now[0])
    assert b.comment_ready is False
    b.poll(set())
    assert b.comment_ready is False
    b.poll({"comment"})
    assert b.comment_ready is True
    now[0] += PAGE_READY_SECONDS + 1
    assert b.comment_ready is False
