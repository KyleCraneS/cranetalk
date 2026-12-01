import asyncio
import json

import pytest

from sph_helper.bridge import PageError, PageTimeout
from sph_helper.guard import LocalGuard
from sph_helper.platform import PlatformError, Unauthorized
from sph_helper.runner import Runner, install_dir


class FakeClient:
    def __init__(self, tasks=None) -> None:
        self.tasks = list(tasks or [])
        self.reports = []
        self.beats = []
        self.beat_reply = {"limits": {"per_day": 20}}

    def heartbeat(self, info):
        self.beats.append(info)
        return self.beat_reply

    def next(self):
        if not self.tasks:
            return {"kind": "idle", "wait": 60}
        t = self.tasks.pop(0)
        if isinstance(t, Exception):
            raise t
        return t

    def report_scan(self, **kw):
        self.reports.append(("scan", kw))

    def report_comment(self, comment_id, outcome, detail=""):
        self.reports.append(("comment", comment_id, outcome, detail))

    def report_search(self, search_id, accounts, error=""):
        self.reports.append(("search", search_id, accounts, error))


class FakeBridge:
    def __init__(self, replies=None) -> None:
        self.replies = dict(replies or {})
        self.calls = []
        self.timeouts = {}
        self.page_ready = True
        self.comment_ready = True
        self.self_info = {"username": "v2_me", "nickname": "我"}

    async def call(self, action, params, timeout=60):
        self.calls.append((action, params))
        self.timeouts[action] = timeout
        r = self.replies.get(action, {})
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture(autouse=True)
def _own_data_dir(tmp_path, monkeypatch):
    """Runner.run 一开始会清 %LOCALAPPDATA%\\sph-helper\\material-tmp：测试一律指到临时目录，不碰本机真的数据目录。"""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))


COMMENT = {"kind": "comment", "comment_id": 9,"content": "写得真好",
           "video": {"object_id": "o1", "nonce_id": "n1"}, "blogger": {"username": "v2_b", "nickname": "博主"}}


def make(tmp_path, client, bridge, now=1_000_000.0):
    return Runner(client, bridge, LocalGuard(tmp_path / "sent.json", lambda: now), clock=lambda: now,
                  detect=lambda: {"running": True, "version": "4.1.2.17"})


async def test_comment_success_verified(tmp_path):
    client, bridge = FakeClient([COMMENT]), FakeBridge({"post_comment": {}, "verify_comment": {"found": True}})
    r = make(tmp_path, client, bridge)
    await r.step()
    assert client.reports == [("comment", 9, "sent", "")]
    assert [c[0] for c in bridge.calls] == ["post_comment", "verify_comment"]
    assert bridge.calls[0][1]["content"] == "写得真好" and bridge.calls[0][1]["object_id"] == "o1"
    assert "sent_at" not in bridge.calls[0][1]
    assert bridge.calls[1][1]["sent_at"] == 1_000_000                    # 核对按发出的时间比，不按核对时的时间
    assert not r.guard.allow(1)       # 已记入本机发送记录


@pytest.mark.parametrize("verify,detail", [
    # 读完了没找到：说读了几页；页面提前停下时括号里带原因
    ({"found": False, "pages": 3}, "评论区前 3 页没读到"),
    ({"found": False, "pages": 1, "note": "评论区第 2 页读取出错：x"}, "评论区前 1 页没读到（评论区第 2 页读取出错：x）"),
    ({"found": False}, "评论区没读到"),
    ({"found": False, "pages": True, "note": "  "}, "评论区没读到"),
    # 核对本身出错：带上原因
    (PageError("读不到评论"), "核对出错：读不到评论"),
    (PageTimeout("页面 150 秒内没有回应：verify_comment"), "核对出错：页面 150 秒内没有回应：verify_comment"),
    (RuntimeError(""), "核对出错：RuntimeError"),
])
async def test_comment_unverified(tmp_path, verify, detail):
    client, bridge = FakeClient([COMMENT]), FakeBridge({"post_comment": {}, "verify_comment": verify})
    await make(tmp_path, client, bridge).step()
    assert client.reports == [("comment", 9, "sent_unverified", detail)]


async def test_timeout_reports_unknown(tmp_path):
    client, bridge = FakeClient([COMMENT]), FakeBridge({"post_comment": PageTimeout("页面没回应")})
    r = make(tmp_path, client, bridge)
    await r.step()
    assert client.reports[0][:3] == ("comment", 9, "unknown")
    assert not r.guard.allow(1)       # 可能已经发出去了，保守计入


def page_error(text, not_sent=False):
    e = PageError(text)
    e.not_sent = not_sent
    return e


@pytest.mark.parametrize("text,not_sent,outcome", [
    ("操作过于频繁", False, "risk"), ("账号受限", True, "risk"), ("被限制发言", False, "risk"),
    ("存在风险", False, "risk"), ("找不到评论框", True, "failed"), ("页面报了个怪错", False, "unknown")])
async def test_risk_detection(tmp_path, text, not_sent, outcome):
    client, bridge = FakeClient([COMMENT]), FakeBridge({"post_comment": page_error(text, not_sent)})
    r = make(tmp_path, client, bridge)
    await r.step()
    assert client.reports[0][:3] == ("comment", 9, outcome)
    assert text in client.reports[0][3]
    # 只有明确没发出去才不占额度；其余保守计入
    assert r.guard.allow(1) is (outcome == "failed" or not_sent)


async def test_local_guard_blocks(tmp_path):
    client, bridge = FakeClient([COMMENT]), FakeBridge()
    r = make(tmp_path, client, bridge)
    r.guard.record()
    r.limits = {"per_day": 1}
    await r.step()
    assert client.reports == [("comment", 9, "failed", "本机已达每日上限")]
    assert bridge.calls == []


@pytest.mark.parametrize("sent_before, per_day, comment_sent", [
    (100, 300, True),             # h9：平台设 300，第 101 条照发（h8 以前本机 100 条就拦了）
    (300, 300, False),            # 满 300 条：第 301 条拦
    (150, 150, False),
    (20, None, False),            # 平台没下发每天上限：用默认值 20
])
async def test_local_per_day_follows_the_platform_without_a_hard_cap(tmp_path, sent_before, per_day, comment_sent):
    client, bridge = FakeClient([COMMENT]), FakeBridge({"post_comment": {}, "verify_comment": {"found": True}})
    r = make(tmp_path, client, bridge)
    for _ in range(sent_before):
        r.guard.record()
    r.limits = {} if per_day is None else {"per_day": per_day}
    await r.step()
    if comment_sent:
        assert client.reports == [("comment", 9, "sent", "")]
    else:
        assert client.reports == [("comment", 9, "failed", "本机已达每日上限")] and bridge.calls == []


async def test_scan_reports_videos(tmp_path):
    vids = [{"object_id": "o1", "nonce_id": "n", "description": "d", "published_at": 1, "comment_count": 2,
             "like_count": 3, "junk": "x"}]
    client = FakeClient([{"kind": "scan", "blogger_id": 4, "username": "v2_b"}])
    bridge = FakeBridge({"user_videos": {"videos": vids}})
    await make(tmp_path, client, bridge).step()
    assert bridge.calls == [("user_videos", {"username": "v2_b"})]
    kind, kw = client.reports[0]
    assert kind == "scan" and kw["blogger_id"] == 4 and kw["ok"] is True and kw["risk"] is False
    assert kw["videos"] == [{k: v for k, v in vids[0].items() if k != "junk"}]


def _vids(n, prefix="v"):
    return [{"object_id": f"{prefix}{i}", "nonce_id": "n"} for i in range(n)]


@pytest.mark.parametrize("max_videos,sent", [
    (35, 35), ("35", 35), (5000, 1000),                                # 平台给的条数照传，最多 1000
    (None, None), (0, None), (-1, None), ("很多", None), (True, None),   # 没给、写错：只读第一页（旧平台）
    (float("inf"), None), (float("nan"), None),
])
async def test_scan_passes_max_videos(tmp_path, max_videos, sent):
    task = {"kind": "scan", "blogger_id": 4, "username": "v2_b"}
    if max_videos is not None:
        task["max_videos"] = max_videos
    client, bridge = FakeClient([task]), FakeBridge({"user_videos": {"videos": _vids(3), "reached_end": True}})
    await make(tmp_path, client, bridge).step()
    assert bridge.calls == [("user_videos", {"username": "v2_b", **({"max_videos": sent} if sent else {})})]
    assert bridge.timeouts == {"user_videos": 220}                    # 容得下页面 120 秒的翻页
    kw = client.reports[0][1]
    assert kw["ok"] is True and len(kw["videos"]) == 3 and kw["reached_end"] is True


@pytest.mark.parametrize("max_videos,returned,reported,end_in,end_out", [
    (1000, 1200, 1000, True, False),        # 页面多给了：只报 1000 条，少报了就不算翻到底
    (1000, 640, 640, True, True),
    (1000, 640, 640, False, False),         # 因为页数、时间上限停下：页面报 false
    (1000, 640, 640, "true", False),        # 只认布尔 true
    (None, 60, 50, True, False),            # 旧平台：最多 50 条
])
async def test_scan_caps_videos_and_reports_reached_end(tmp_path, max_videos, returned, reported, end_in, end_out):
    task = {"kind": "scan", "blogger_id": 4, "username": "v2_b"}
    if max_videos is not None:
        task["max_videos"] = max_videos
    client = FakeClient([task])
    bridge = FakeBridge({"user_videos": {"videos": _vids(returned), "reached_end": end_in}})
    await make(tmp_path, client, bridge).step()
    kw = client.reports[0][1]
    assert [v["object_id"] for v in kw["videos"]] == [f"v{i}" for i in range(reported)]   # 主页顺序不动
    assert kw["reached_end"] is end_out


async def test_scan_later_page_error_reports_videos_read_so_far(tmp_path, capsys):
    # 页面往后翻时第 3 页偶发出错：先报前面读到的，reached_end 是 false，本机记一行
    stopped = "主页第 3 页读取出错：系统繁忙，请稍后再试"
    client = FakeClient([{"kind": "scan", "blogger_id": 4, "username": "v2_b", "max_videos": 1000}])
    bridge = FakeBridge({"user_videos": {"videos": _vids(30), "reached_end": True, "stopped": stopped}})
    await make(tmp_path, client, bridge).step()
    kind, kw = client.reports[0]
    assert kind == "scan" and kw["ok"] is True and kw["risk"] is False and kw["error"] == ""
    assert [v["object_id"] for v in kw["videos"]] == [f"v{i}" for i in range(30)]
    assert kw["reached_end"] is False                                   # 页面就算说了 true，没翻完也不算到底
    out = capsys.readouterr().out
    assert "博主 4 主页没翻完" in out and "30 个视频" in out and stopped in out


async def test_scan_later_page_risk_text_still_reports_risk(tmp_path):
    stopped = "主页第 2 页读取出错：操作太频繁，请稍后再试"
    client = FakeClient([{"kind": "scan", "blogger_id": 4, "username": "v2_b", "max_videos": 1000}])
    bridge = FakeBridge({"user_videos": {"videos": _vids(15), "reached_end": False, "stopped": stopped}})
    await make(tmp_path, client, bridge).step()
    kw = client.reports[0][1]
    assert kw["ok"] is False and kw["risk"] is True and kw["error"] == stopped and kw["videos"] == []


async def test_scan_truncates_description_to_2000_chars(tmp_path):
    vids = [{"object_id": "o1", "nonce_id": "n", "description": "长" * 2500},
            {"object_id": "o2", "nonce_id": "n", "description": "短"}]
    client = FakeClient([{"kind": "scan", "blogger_id": 4, "username": "v2_b", "max_videos": 15}])
    bridge = FakeBridge({"user_videos": {"videos": vids, "reached_end": True}})
    await make(tmp_path, client, bridge).step()
    out = client.reports[0][1]["videos"]
    assert out[0]["description"] == "长" * 2000 and out[1]["description"] == "短"
    assert vids[0]["description"] == "长" * 2500                         # 页面给的原数据不动


async def test_scan_failures(tmp_path):
    client = FakeClient([{"kind": "scan", "blogger_id": 4, "username": "u"},
                         {"kind": "scan", "blogger_id": 5, "username": "u"}])
    bridge = FakeBridge({"user_videos": PageError("操作太频繁")})
    r = make(tmp_path, client, bridge)
    await r.step()
    bridge.replies["user_videos"] = PageTimeout("慢")
    await r.step()
    assert client.reports[0][1]["risk"] is True and client.reports[0][1]["ok"] is False
    assert client.reports[1][1]["risk"] is False and client.reports[1][1]["ok"] is False and client.reports[1][1]["error"]


async def test_search_reports_accounts(tmp_path):
    accounts = [{"username": "v2_a", "nickname": "甲", "extra": 1}]
    client = FakeClient([{"kind": "search", "search_id": "s1", "query": ""},
                         {"kind": "search", "search_id": "s2", "query": "咖啡"}])
    bridge = FakeBridge({"search": {"accounts": accounts}})
    r = make(tmp_path, client, bridge)
    await r.step()
    bridge.replies["search"] = PageError("没有搜索框")
    await r.step()
    assert bridge.calls[0] == ("search", {"query": ""}) and bridge.calls[1] == ("search", {"query": "咖啡"})
    assert client.reports[0] == ("search", "s1", [{"username": "v2_a", "nickname": "甲"}], "")
    assert client.reports[1][:3] == ("search", "s2", []) and "没有搜索框" in client.reports[1][3]


@pytest.mark.parametrize("wait,expected", [(1, 5), (60, 60), (9999, 300), ("abc", 30)])
async def test_idle_wait_is_clamped(tmp_path, wait, expected):
    client = FakeClient([{"kind": "idle", "wait": wait}])
    assert await make(tmp_path, client, FakeBridge()).step() == expected


async def test_heartbeat_carries_all_fields(tmp_path):
    client, bridge = FakeClient(), FakeBridge()
    r = make(tmp_path, client, bridge)
    await r.heartbeat()
    assert client.beats[0] == {"wx_nickname": "我", "wx_username": "v2_me", "version": r.version, "page_ready": True,
                               "wechat_running": True, "wechat_version": "4.1.2.17", "self_username": "v2_me",
                               "cert_trusted": True, "comment_ready": True, "install_dir": install_dir()}
    client2, bridge2 = FakeClient(), FakeBridge()
    bridge2.self_info, bridge2.page_ready = {}, False
    await make(tmp_path, client2, bridge2).heartbeat()
    assert client2.beats[0]["wx_nickname"] == "" and client2.beats[0]["self_username"] == "" \
        and client2.beats[0]["page_ready"] is False


async def test_heartbeat_updates_limits(tmp_path):
    client = FakeClient()
    client.beat_reply = {"limits": {"per_day": 3}}
    r = make(tmp_path, client, FakeBridge())
    await r.heartbeat()
    assert r.limits["per_day"] == 3


async def test_unauthorized_stops(tmp_path, capsys):
    client = FakeClient([Unauthorized("小助手需要重新配对")])
    r = make(tmp_path, client, FakeBridge())
    stop = asyncio.Event()
    await asyncio.wait_for(r.run(stop), 5)
    assert r.unauthorized and stop.is_set()
    assert "需要重新配对" in capsys.readouterr().out


async def test_unauthorized_in_heartbeat_stops(tmp_path):
    class BadBeat(FakeClient):
        def heartbeat(self, info):
            raise Unauthorized("x")

    r = make(tmp_path, BadBeat(), FakeBridge())
    await asyncio.wait_for(r.run(asyncio.Event()), 5)
    assert r.unauthorized


async def test_platform_error_retries_then_stop(tmp_path):
    client = FakeClient([PlatformError("连不上平台")])
    r = make(tmp_path, client, FakeBridge())
    stop = asyncio.Event()
    waits = []

    async def fake_nap(stop_event, seconds):
        waits.append(seconds)
        stop_event.set()

    r._nap = fake_nap
    await asyncio.wait_for(r.run(stop), 5)
    assert 15 in waits and not r.unauthorized


async def test_report_failure_is_retried(tmp_path):
    class Flaky(FakeClient):
        n = 0

        def report_comment(self, comment_id, outcome, detail=""):
            Flaky.n += 1
            if Flaky.n < 3:
                raise PlatformError("断了")
            super().report_comment(comment_id, outcome, detail)

    client = Flaky([COMMENT])
    r = make(tmp_path, client, FakeBridge({"post_comment": {}, "verify_comment": {"found": True}}))

    async def no_wait(stop, seconds):
        return None

    r._nap = no_wait
    await r.step()
    assert client.reports == [("comment", 9, "sent", "")] and Flaky.n == 3


# ---- 修正轮 1 ----

async def test_bad_task_fields_are_skipped(tmp_path):
    client = FakeClient([{"kind": "comment", "content": "x"}, {"kind": "comment", "comment_id": "abc"},
                         {"kind": "scan"}, {"kind": "search"}, {"kind": "comment", "comment_id": None}])
    r = make(tmp_path, client, FakeBridge())
    for _ in range(5):
        await r.step()
    assert client.reports == []


async def test_non_numeric_per_day_falls_back(tmp_path):
    client, bridge = FakeClient([COMMENT]), FakeBridge({"post_comment": {}, "verify_comment": {"found": True}})
    r = make(tmp_path, client, bridge)
    r.limits = {"per_day": "很多"}
    await r.step()
    assert client.reports == [("comment", 9, "sent", "")]


async def test_record_oserror_does_not_block_report(tmp_path):
    client, bridge = FakeClient([COMMENT]), FakeBridge({"post_comment": {}, "verify_comment": {"found": True}})
    r = make(tmp_path, client, bridge)

    def boom():
        raise OSError("磁盘满了")

    r.guard.record = boom
    await r.step()
    assert client.reports == [("comment", 9, "sent", "")]


async def test_unexpected_error_after_post_still_reports(tmp_path):
    client = FakeClient([COMMENT])
    bridge = FakeBridge({"post_comment": {}, "verify_comment": RuntimeError("意外")})
    await make(tmp_path, client, bridge).step()
    assert client.reports[0][:3] == ("comment", 9, "sent_unverified")
    client2 = FakeClient([COMMENT])
    await make(tmp_path, client2, FakeBridge({"post_comment": RuntimeError("意外")})).step()
    assert client2.reports[0][:3] == ("comment", 9, "unknown")


async def test_run_survives_unexpected_exception(tmp_path):
    class Odd(FakeClient):
        def next(self):
            if not self.tasks:
                raise ValueError("平台回了怪东西")
            return self.tasks.pop(0)

    client = Odd([COMMENT])
    r = make(tmp_path, client, FakeBridge({"post_comment": {}, "verify_comment": {"found": True}}))
    stop = asyncio.Event()
    waits = []

    async def nap(stop_event, seconds):
        waits.append(seconds)
        if seconds == 15 and len(client.reports) == 1:
            stop_event.set()

    r._nap = nap
    await asyncio.wait_for(r.run(stop), 5)
    assert client.reports == [("comment", 9, "sent", "")]       # 只发了一遍
    assert 15 in waits


async def test_search_truncated_to_30(tmp_path):
    accounts = [{"username": f"u{i}", "nickname": "n"} for i in range(45)]
    client = FakeClient([{"kind": "search", "search_id": "s", "query": "x"}])
    await make(tmp_path, client, FakeBridge({"search": {"accounts": accounts}})).step()
    assert len(client.reports[0][2]) == 30


async def test_scan_drops_videos_without_object_id(tmp_path):
    vids = [{"object_id": "", "description": "空"}, {"description": "缺"}, {"object_id": None},
            {"object_id": "ok1"}] + [{"object_id": f"v{i}"} for i in range(60)]
    client = FakeClient([{"kind": "scan", "blogger_id": 1, "username": "u"}])
    await make(tmp_path, client, FakeBridge({"user_videos": {"videos": vids}})).step()
    out = client.reports[0][1]["videos"]
    assert len(out) == 50 and out[0]["object_id"] == "ok1" and all(v["object_id"] for v in out)


async def test_4xx_not_retried_but_5xx_is(tmp_path):
    class Rej(FakeClient):
        n = 0

        def report_comment(self, comment_id, outcome, detail=""):
            Rej.n += 1
            raise PlatformError("参数不对", status=422)

    r = make(tmp_path, Rej([COMMENT]), FakeBridge({"post_comment": {}, "verify_comment": {"found": True}}))

    async def nap(stop, seconds):
        return None

    r._nap = nap
    await r.step()
    assert Rej.n == 1

    class Down(FakeClient):
        n = 0

        def report_comment(self, comment_id, outcome, detail=""):
            Down.n += 1
            raise PlatformError("坏了", status=502)

    r2 = make(tmp_path, Down([COMMENT]), FakeBridge({"post_comment": {}, "verify_comment": {"found": True}}))
    r2._nap = nap
    await r2.step()
    assert Down.n == 3


async def test_run_helper_reports_crash(capsys, monkeypatch):
    from sph_helper.__main__ import _run_helper
    import sph_helper.__main__ as m

    class Master:
        async def run(self):
            raise OSError("端口被占用")

        def shutdown(self):
            pass

    class R:
        async def wait_until_cert(self, stop):
            return True

        async def run(self, stop):
            await stop.wait()

    monkeypatch.setattr(m, "_make_master", lambda *a, **k: Master())
    rc = await _run_helper(R(), object(), None)
    assert rc == 1 and "端口被占用" in capsys.readouterr().out


# ---- 最终审查修正 ----

async def test_comment_timeouts_survive_background_throttling(tmp_path):
    # bridge 的总超时从入队算起，里面含最多 60 秒的领取窗口
    client, bridge = FakeClient([COMMENT]), FakeBridge({"post_comment": {}, "verify_comment": {"found": True}})
    await make(tmp_path, client, bridge).step()
    # h10：发评论前找视频最多 100 秒（含 60 秒领取窗口共 240）；核对的找视频和核对共用 45 秒，仍是 150
    assert bridge.timeouts == {"post_comment": 240, "verify_comment": 150}
    client2, bridge2 = FakeClient([{"kind": "search", "search_id": "s", "query": ""}]), FakeBridge({"search": {}})
    await make(tmp_path, client2, bridge2).step()
    assert bridge2.timeouts == {"search": 90}                  # 领取窗口 60 秒之后还要留出执行的时间


@pytest.mark.parametrize("video_extra,expected", [
    ({"published_at": 1794438000}, 1794438000),          # 平台给视频的发布时间（整数秒）
    ({"published_at": "1794438000"}, 1794438000),
    ({}, None),                                          # 旧平台不给：不传，页面照旧从主页第 1 页找
    ({"published_at": None}, None),
    ({"published_at": 0}, None),
    ({"published_at": -5}, None),
    ({"published_at": "abc"}, None),
    ({"published_at": True}, None),
])
async def test_comment_passes_published_at_to_page(tmp_path, video_extra, expected):
    task = {**COMMENT, "video": {**COMMENT["video"], **video_extra}}
    client, bridge = FakeClient([task]), FakeBridge({"post_comment": {}, "verify_comment": {"found": True}})
    await make(tmp_path, client, bridge).step()
    assert client.reports == [("comment", 9, "sent", "")]
    assert [c[0] for c in bridge.calls] == ["post_comment", "verify_comment"]
    for _, params in bridge.calls:                       # 发评论和核对都带
        if expected is None:
            assert "published_at" not in params
        else:
            assert params["published_at"] == expected and type(params["published_at"]) is int


def test_post_timeout_leaves_room_before_platform_marks_unconfirmed():
    # 发评论 240 + 核对 150 + 上报重试约 70 秒，要小于平台把「发送中」记成「结果未确认」的 600 秒
    assert runner_mod.POST_TIMEOUT == 240 and runner_mod.VERIFY_TIMEOUT == 150
    assert runner_mod.POST_TIMEOUT + runner_mod.VERIFY_TIMEOUT + 70 < 600


async def test_heartbeat_reports_cert_comment_and_package_version(tmp_path, monkeypatch):
    import sph_helper.runner as runner_mod
    monkeypatch.setattr(runner_mod, "package_version", lambda: "20261113-h5")
    client, bridge = FakeClient(), FakeBridge()
    bridge.comment_ready = False
    calls = []
    r = Runner(client, bridge, LocalGuard(tmp_path / "sent.json", lambda: 1.0), detect=lambda: {},
               cert_check=lambda: calls.append(1) or False)
    await r.heartbeat()
    await r.heartbeat()
    assert client.beats[0]["cert_trusted"] is False and client.beats[0]["comment_ready"] is False
    assert client.beats[0]["version"] == "20261113-h5" and client.beats[1]["version"] == "20261113-h5"
    assert len(calls) == 1                                   # 证书状态缓存，60 秒内不重复查


async def test_cert_state_refreshes_after_a_minute(tmp_path, monkeypatch):
    import sph_helper.runner as runner_mod
    now = [1000.0]
    monkeypatch.setattr(runner_mod.time, "monotonic", lambda: now[0])
    answers = iter([False, True])
    client = FakeClient()
    r = Runner(client, FakeBridge(), LocalGuard(tmp_path / "sent.json", lambda: 1.0), detect=lambda: {},
               cert_check=lambda: next(answers))
    await r.heartbeat()
    now[0] += 61
    await r.heartbeat()
    assert [b["cert_trusted"] for b in client.beats] == [False, True]


async def test_wait_until_cert_heartbeats_until_trusted(tmp_path, capsys):
    answers = iter([False, False, True])
    client, bridge = FakeClient(), FakeBridge()
    r = Runner(client, bridge, LocalGuard(tmp_path / "sent.json", lambda: 1.0), detect=lambda: {},
               cert_check=lambda: next(answers))
    assert await asyncio.wait_for(r.wait_until_cert(asyncio.Event(), poll=0.01), 5) is True
    assert len(client.beats) == 2
    assert all(b["cert_trusted"] is False and b["page_ready"] is False for b in client.beats)
    out = capsys.readouterr().out
    assert out.count("准备环境.cmd") == 1   # 提示只打印一次
    assert out.count("证书已信任，开始工作。之前已经开着的视频号窗口请关掉重开。") == 1
    assert out.index("准备环境.cmd") < out.index("证书已信任，开始工作")


async def test_wait_until_cert_is_silent_when_already_trusted(tmp_path, capsys):
    r = Runner(FakeClient(), FakeBridge(), LocalGuard(tmp_path / "sent.json", lambda: 1.0), detect=lambda: {},
               cert_check=lambda: True)
    assert await asyncio.wait_for(r.wait_until_cert(asyncio.Event(), poll=0.01), 5) is True
    assert capsys.readouterr().out == ""        # 没打印过「还没信任」就不用说「已信任」


async def test_wait_until_cert_returns_false_on_stop(tmp_path):
    stop = asyncio.Event()
    r = Runner(FakeClient(), FakeBridge(), LocalGuard(tmp_path / "sent.json", lambda: 1.0), detect=lambda: {},
               cert_check=lambda: False)
    task = asyncio.create_task(r.wait_until_cert(stop, poll=10))
    await asyncio.sleep(0.05)
    stop.set()
    assert await asyncio.wait_for(task, 5) is False


async def test_wait_until_cert_returns_false_when_unpaired(tmp_path):
    class BadBeat(FakeClient):
        def heartbeat(self, info):
            raise Unauthorized("x")

    r = Runner(BadBeat(), FakeBridge(), LocalGuard(tmp_path / "sent.json", lambda: 1.0), detect=lambda: {},
               cert_check=lambda: False)
    assert await asyncio.wait_for(r.wait_until_cert(asyncio.Event(), poll=0.01), 5) is False
    assert r.unauthorized


# ---- 素材收集（读懂视频再评论） ----

import threading  # noqa: E402
from pathlib import Path  # noqa: E402

import sph_helper  # noqa: E402
import sph_helper.runner as runner_mod  # noqa: E402

BODY_KEYS = {"video_id", "ok", "kind", "frames", "audio", "audio_format", "duration", "comments", "reply_candidates", "music", "used", "note"}
MATERIAL = {"kind": "material", "video_id": 12, "object_id": "o1", "nonce_id": "n1", "username": "v2_b",
            "want_audio": True}


class MaterialClient(FakeClient):
    def __init__(self, tasks=None, error=None) -> None:
        super().__init__(tasks)
        self.error = error
        self.material_calls = 0

    def report_material(self, **body):
        self.material_calls += 1
        if self.error is not None:
            raise self.error
        self.reports.append(("material", body))


def make_material(tmp_path, client, bridge, **kw):
    return Runner(client, bridge, LocalGuard(tmp_path / "sent.json", lambda: 1.0), detect=lambda: {},
                  material_dir=tmp_path / "material", **kw)


async def _no_nap(stop, seconds):
    return None


async def test_runner_reports_material(tmp_path):
    client = MaterialClient([MATERIAL])
    bridge = FakeBridge({"hot_comments": {"comments": [{"content": "好听", "like_count": 3, "nickname": "某人"}]},
                         "post_media": PageError("没找到这个作品")})
    r = make_material(tmp_path, client, bridge)
    assert await r.step() == 0
    kind, body = client.reports[0]
    assert kind == "material" and set(body) == BODY_KEYS
    assert body["video_id"] == 12 and body["ok"] is True and body["used"] == ["comments"]
    assert body["comments"] == [{"content": "好听", "like_count": 3}]
    assert [c[0] for c in bridge.calls] == ["hot_comments", "post_media"]       # 页面动作经事件循环执行
    # h10：页面那边找视频最多 100 秒，单个页面动作等 240 秒
    assert bridge.timeouts["hot_comments"] == 240 and bridge.timeouts["post_media"] == 240
    work = tmp_path / "material"
    assert not work.exists() or list(work.iterdir()) == []


async def test_bad_material_task_is_skipped(tmp_path):
    client = MaterialClient([{"kind": "material", "video_id": "abc"}, {"kind": "material"}])
    r = make_material(tmp_path, client, FakeBridge())
    await r.step()
    await r.step()
    assert client.reports == [] and client.material_calls == 0


async def test_material_timeout_reports_failure_and_cancels(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_mod, "MATERIAL_TIMEOUT", 0.2)
    seen = {}

    def slow_collect(task, page, session, tmp_root, *, cancel):
        seen["cancel"] = cancel
        cancel.wait(5)                                   # 线程不会被取消，只能等它看到信号自己结束
        seen["finished"] = True
        return {"video_id": 12, "ok": True}

    client = MaterialClient([MATERIAL])
    r = make_material(tmp_path, client, FakeBridge(), collect=slow_collect)
    await asyncio.wait_for(r.step(), 5)
    body = client.reports[0][1]
    assert set(body) == BODY_KEYS and body["ok"] is False and body["video_id"] == 12
    assert "超过" in body["note"] and body["used"] == [] and body["frames"] == []
    assert seen["cancel"].is_set()
    for _ in range(250):
        if seen.get("finished"):
            break
        await asyncio.sleep(0.02)
    assert seen.get("finished")


def test_material_timeout_is_840_and_collect_deadline_shorter():
    # h8 长视频：收集总期限 720 秒、抽帧 240 秒、宽限 60 秒；Runner 等 840 秒，要小于平台退回素材任务的 1200 秒
    from sph_helper import material
    assert (material.COLLECT_DEADLINE, material.EXTRACT_SECONDS, material.FINAL_GRACE) == (720, 240, 60)
    assert runner_mod.MATERIAL_TIMEOUT == 840
    assert material.COLLECT_DEADLINE + material.FINAL_GRACE < runner_mod.MATERIAL_TIMEOUT < 1200


async def test_material_stops_with_helper(tmp_path):
    started = threading.Event()

    def slow_collect(task, page, session, tmp_root, *, cancel):
        started.set()
        cancel.wait(5)
        return {"video_id": 12, "ok": True}

    client = MaterialClient([MATERIAL])
    r = make_material(tmp_path, client, FakeBridge(), collect=slow_collect)
    r._stop = asyncio.Event()
    step = asyncio.create_task(r.step())
    assert await asyncio.to_thread(started.wait, 5)
    r._stop.set()
    await asyncio.wait_for(step, 5)
    body = client.reports[0][1]
    assert body["ok"] is False and "停止" in body["note"]


async def test_material_collect_crash_reports_failure_without_details(tmp_path, capsys):
    def broken(task, page, session, tmp_root, *, cancel):
        raise RuntimeError("https://finder.video.qq.com/x?token=SECRET")

    client = MaterialClient([MATERIAL])
    await make_material(tmp_path, client, FakeBridge(), collect=broken).step()
    body = client.reports[0][1]
    assert body["ok"] is False and "小助手出错" in body["note"] and set(body) == BODY_KEYS
    out = json.dumps(body, ensure_ascii=False) + capsys.readouterr().out
    assert "SECRET" not in out and "finder.video.qq.com" not in out


@pytest.mark.parametrize("status,tries", [(409, 1), (404, 1), (413, 1), (422, 1), (502, 3)])
async def test_material_report_retry_rules(tmp_path, status, tries):
    client = MaterialClient([MATERIAL], error=PlatformError("平台拒收", status=status))
    r = make_material(tmp_path, client, FakeBridge({"hot_comments": {"comments": []},
                                                     "post_media": PageError("没找到")}))
    r._nap = _no_nap
    await r.step()
    assert client.material_calls == tries                 # 409、404 等 4xx 不重试；5xx 重试 3 次


@pytest.mark.parametrize("status", [409, 502])
async def test_material_log_does_not_claim_reported_when_report_fails(tmp_path, capsys, status):
    """平台拒收（409）或 5xx 重试用完（502）：日志不能写「已上报」，要写上报没成功（修正 M-7）。"""
    client = MaterialClient([MATERIAL], error=PlatformError("平台拒收", status=status))
    r = make_material(tmp_path, client, FakeBridge({"hot_comments": {"comments": []},
                                                     "post_media": PageError("没找到")}))
    r._nap = _no_nap
    await r.step()
    out = capsys.readouterr().out
    assert "已上报" not in out
    assert "视频 12 的素材上报没成功" in out


async def test_material_log_says_reported_only_when_platform_accepts(tmp_path, capsys):
    client = MaterialClient([MATERIAL])
    r = make_material(tmp_path, client, FakeBridge({"hot_comments": {"comments": []},
                                                     "post_media": PageError("没找到")}))
    await r.step()
    out = capsys.readouterr().out
    assert "视频 12 的素材已上报" in out and "没成功" not in out


async def test_material_log_has_no_secrets(tmp_path, capsys):
    url = "https://finder.video.qq.com/251/20302/stodownload?encfilekey=FILEKEYSECRET&token=TOKENSECRET"
    media = {"kind": "video", "media": {"url": url, "decode_key": "2136343393", "duration": 20, "size": 1,
                                        "specs": [], "cover_url": "https://finder.video.qq.com/cover?token=COVERSECRET"}}

    class NoNet:
        def open(self, req, timeout=None):
            raise ValueError(f"unknown url type: {req.full_url}")

    client = MaterialClient([MATERIAL])
    bridge = FakeBridge({"hot_comments": {"comments": [{"content": "好", "like_count": 1}]}, "post_media": media})
    await make_material(tmp_path, client, bridge, session=NoNet()).step()
    out = capsys.readouterr().out + json.dumps(client.reports, ensure_ascii=False)
    for secret in ("FILEKEYSECRET", "TOKENSECRET", "COVERSECRET", "2136343393", "finder.video.qq.com"):
        assert secret not in out
    assert "素材" in out


def test_install_dir_for_package_and_source(tmp_path):
    root = tmp_path / "sph-helper-20261115-h6"
    (root / "app" / "sph_helper").mkdir(parents=True)
    (root / "runtime").mkdir()
    (root / "启动小助手.cmd").write_text("x", encoding="utf-8")
    assert install_dir(root / "app" / "sph_helper") == str(root)          # 安装包：app\sph_helper 的再上一层
    src = tmp_path / "helper" / "sph_helper"
    src.mkdir(parents=True)
    assert install_dir(src) == str(tmp_path / "helper")                   # 源码：helper\ 这一层
    real = Path(install_dir())
    assert real == Path(sph_helper.__file__).resolve().parent.parent and (real / "启动小助手.cmd").exists()
    long = Path("C:/" + "很长的文件夹" * 60) / "app" / "sph_helper"
    assert len(install_dir(long)) <= 260


async def test_material_through_real_page_bridge(tmp_path):
    """真的 PageBridge：工作线程里的 collect 把命令交回事件循环，只有带评论区能力的窗口领得到。"""
    from sph_helper.bridge import PageBridge

    bridge = PageBridge(claim_seconds=5)
    seen = []

    async def page():                                    # 模拟一个打开了评论区的视频号窗口
        while True:
            cmd = bridge.poll({"comment"})
            if cmd["action"] == "hot_comments":
                seen.append(cmd["action"])
                bridge.deliver({"id": cmd["id"], "ok": True, "data": {"comments": [{"content": "真好", "like_count": 2}]}})
            elif cmd["action"] == "post_media":
                seen.append(cmd["action"])
                bridge.deliver({"id": cmd["id"], "ok": False, "error": "没找到这个作品"})
            await asyncio.sleep(0.01)

    client = MaterialClient([MATERIAL])
    poller = asyncio.create_task(page())
    try:
        await asyncio.wait_for(make_material(tmp_path, client, bridge).step(), 10)
    finally:
        poller.cancel()
    body = client.reports[0][1]
    assert seen == ["hot_comments", "post_media"]
    assert body["comments"] == [{"content": "真好", "like_count": 2}] and body["used"] == ["comments"]
    assert "没找到这个作品" in body["note"]


async def test_run_clears_material_tmp_leftovers_at_start(tmp_path):
    """M-8：小助手崩溃或断电后，material-tmp 里残留的博主视频不能一直留着。Runner.run 一开始就全清
    （这时没有正在收集的任务，新的残留也清），只碰 material- 开头的目录。"""
    root = tmp_path / "material"
    left = root / "material-abc123"
    left.mkdir(parents=True)
    (left / "video.mp4").write_bytes(b"x" * 1024)                     # 刚写的（不到 1 小时）也要清
    other = root / "keep-me"
    other.mkdir()
    (root / "note.txt").write_text("别动", encoding="utf-8")
    client = FakeClient([Unauthorized("小助手需要重新配对")])            # 第一步就结束 run
    r = make_material(tmp_path, client, FakeBridge())
    await asyncio.wait_for(r.run(asyncio.Event()), 5)
    assert not left.exists()
    assert other.is_dir() and (root / "note.txt").is_file()


async def test_run_ignores_material_tmp_cleanup_errors(tmp_path, monkeypatch):
    """清残留出错（权限、被占用）不能挡住小助手启动。"""
    from sph_helper import material as material_mod

    def boom(*a, **kw):
        raise RuntimeError("删不掉")

    monkeypatch.setattr(material_mod, "clean_stale", boom)
    client = FakeClient([Unauthorized("小助手需要重新配对")])
    r = make_material(tmp_path, client, FakeBridge())
    await asyncio.wait_for(r.run(asyncio.Event()), 5)
    assert r.unauthorized                                              # 照样跑到了取任务


# ---- h11：回复热评 ----

REPLY_COMMENT = {**COMMENT, "reply": {"comment_id": "15000000000000000001", "nickname": "热评者"}}


async def test_reply_task_passes_reply_comment_id_to_post_and_verify(tmp_path):
    client = FakeClient([REPLY_COMMENT])
    bridge = FakeBridge({"post_comment": {"sent": True, "comment_id": "15000000000000000099"},
                         "verify_comment": {"found": True}})
    await make(tmp_path, client, bridge).step()
    assert client.reports == [("comment", 9, "sent", "")]
    (_, post), (_, verify) = bridge.calls
    assert post["reply_comment_id"] == "15000000000000000001" and "sent_comment_id" not in post
    assert verify["reply_comment_id"] == "15000000000000000001"
    assert verify["sent_comment_id"] == "15000000000000000099"           # 发评论返回的编号交给核对
    assert "nickname" not in post and "nickname" not in verify


async def test_reply_comment_id_may_be_a_number(tmp_path):
    task = {**COMMENT, "reply": {"comment_id": 15000000000000000001}}
    client, bridge = FakeClient([task]), FakeBridge({"post_comment": {}, "verify_comment": {"found": True}})
    await make(tmp_path, client, bridge).step()
    assert bridge.calls[0][1]["reply_comment_id"] == "15000000000000000001"
    assert "sent_comment_id" not in bridge.calls[1][1]                   # 发评论没给编号就不带


@pytest.mark.parametrize("reply", [None, {}, {"nickname": "x"}, {"comment_id": ""}, {"comment_id": None}, "abc"])
async def test_task_without_usable_reply_stays_a_plain_comment(tmp_path, reply):
    task = {**COMMENT, **({"reply": reply} if reply is not None else {})}
    client = FakeClient([task])
    bridge = FakeBridge({"post_comment": {"sent": True, "comment_id": "77"}, "verify_comment": {"found": True}})
    await make(tmp_path, client, bridge).step()
    assert client.reports == [("comment", 9, "sent", "")]
    for _, params in bridge.calls:
        assert set(params) == {"object_id", "nonce_id", "content", "username"} | (
            {"sent_at"} if params is bridge.calls[1][1] else set())


async def test_reply_gone_reason_is_reported_as_failed_verbatim(tmp_path):
    text = "要回复的热评不在了：读不到它的楼中楼（评论没有发出）"
    client, bridge = FakeClient([REPLY_COMMENT]), FakeBridge({"post_comment": page_error(text, True)})
    r = make(tmp_path, client, bridge)
    await r.step()
    assert client.reports == [("comment", 9, "failed", text)]
    assert r.guard.allow(1)                                              # 明确没发出，不占额度
