"""同步间隔按秒算（「接近实时」：默认 15 秒查一次，随机推后最多约 10 秒）。

- 设置键改成 run.interval_seconds（10–7200 秒，只有管理员能改）；旧的 run.interval_minutes 在 config.toml、
  数据库里的设置层照样认（换算成秒），界面再提交旧键就提示刷新页面。
- 随机推后上限 = min(间隔 × 2/3, 60)：15 秒 → 最多 10 秒；60 秒以上和以前一样最多 60 秒。
- 全量重拉按时间算（约每 6 分钟一次），不随同步变勤而变勤。
- 作品资料（标题、评论数、播放量……）没变就不再写库：15 秒一轮时省下大部分写入。
"""
from __future__ import annotations

import random

import pytest

from sph_reply import service
from sph_reply.client import ChannelsError
from sph_reply.config import (DEFAULTS, editable_view, effective_config, load_config, merge_config,
                              validate_patch, validate_user_patch)
from sph_reply.demo import DemoClient
from sph_reply.engine import Engine
from sph_reply.platforms.caps import PLATFORM_CAPS
from sph_reply.store import Store
from test_engine_speed import NOON, Clock, Farm, SqlLog, cfg_for


# ======================= 设置：按秒、旧键照认 =======================

def test_default_is_15_seconds():
    assert DEFAULTS["run"]["interval_seconds"] == 15
    assert "interval_minutes" not in DEFAULTS["run"]
    assert PLATFORM_CAPS["channels"]["default_interval_seconds"] == 15
    cfg = load_config()
    assert cfg["run"]["interval_seconds"] == 15 and "interval_minutes" not in cfg["run"]


def test_old_minutes_in_config_file_still_works(tmp_path):
    old = tmp_path / "old.toml"
    old.write_text("[run]\ninterval_minutes = 2\nkeepalive_seconds = 120\n", encoding="utf-8")
    cfg = load_config(old)
    assert cfg["run"]["interval_seconds"] == 120 and "interval_minutes" not in cfg["run"]
    both = tmp_path / "both.toml"
    both.write_text("[run]\ninterval_minutes = 2\ninterval_seconds = 30\n", encoding="utf-8")
    assert load_config(both)["run"]["interval_seconds"] == 30          # 两个都写了：按秒的为准
    new = tmp_path / "new.toml"
    new.write_text("[run]\ninterval_seconds = 20\n", encoding="utf-8")
    assert load_config(new)["run"]["interval_seconds"] == 20


def test_old_minutes_in_saved_layers_still_work():
    """数据库里旧版本存下的 user:<id> 等设置层：interval_minutes 照样生效，而且按层的先后盖。"""
    file_cfg = load_config()
    cfg = effective_config(file_cfg, [{"run": {"interval_minutes": 3}}])
    assert cfg["run"]["interval_seconds"] == 180 and "interval_minutes" not in cfg["run"]
    # 后面的层（旧键）盖前面的层（新键）
    cfg = effective_config(file_cfg, [{"run": {"interval_seconds": 20}}, {"run": {"interval_minutes": 5}}])
    assert cfg["run"]["interval_seconds"] == 300
    cfg = effective_config(file_cfg, [{"run": {"interval_minutes": 5}}, {"run": {"interval_seconds": 20}}])
    assert cfg["run"]["interval_seconds"] == 20
    merged = merge_config(file_cfg, {"run": {"interval_minutes": 2}})
    assert merged["run"]["interval_seconds"] == 120 and "interval_minutes" not in merged["run"]
    layer = {"run": {"interval_minutes": 3}}
    effective_config(file_cfg, [layer])
    assert layer == {"run": {"interval_minutes": 3}}                    # 不改动入参


def test_patch_validates_seconds():
    assert validate_patch({"run": {"interval_seconds": 15}}) == {"run": {"interval_seconds": 15}}
    assert validate_patch({"run": {"interval_seconds": 10}})["run"]["interval_seconds"] == 10
    assert validate_patch({"run": {"interval_seconds": 7200}})["run"]["interval_seconds"] == 7200
    for bad in (9, 7201, 0, -5):
        with pytest.raises(ValueError, match="10 到 7200"):
            validate_patch({"run": {"interval_seconds": bad}})
    for bad in (True, None, 1.5, "abc"):
        with pytest.raises(ValueError, match="要填整数"):
            validate_patch({"run": {"interval_seconds": bad}})
    # 没刷新的旧页面还会交旧键：提示刷新，不悄悄改成别的值
    with pytest.raises(ValueError, match="刷新"):
        validate_patch({"run": {"interval_minutes": 1}})
    assert editable_view(load_config())["run"] == {"interval_seconds": 15}


def test_only_admins_change_seconds():
    with pytest.raises(ValueError, match="只有管理员能改同步频率"):
        validate_user_patch({"run": {"interval_seconds": 15}})
    assert validate_user_patch({"run": {"interval_seconds": 30}}, admin=True) == {"run": {"interval_seconds": 30}}


# ======================= 引擎：15 秒一轮，最多推后 10 秒 =======================

def _engine(cfg, clock, **kw):
    e = Engine(Store(), cfg, client=DemoClient(NOON), completer=None, clock=clock, spawn=lambda fn: fn(), **kw)
    e.start(run_thread=False)
    return e


def test_engine_uses_seconds_from_settings():
    cfg = load_config()
    clock = Clock()
    e = _engine(cfg, clock)
    assert e._interval() == 15
    e.tick()
    assert e.last_sync_at == NOON and e.next_sync_at == NOON + 15      # 不错开时正好 15 秒后


@pytest.mark.parametrize("interval,cap", [(15, 10), (10, 6), (20, 13), (60, 40), (90, 60), (300, 60), (3600, 60)])
def test_jitter_cap(interval, cap):
    e = _engine(load_config(), Clock(), sync_interval=interval, jitter_rng=random.Random(1))
    assert e._jitter_cap(interval) == cap


def test_15_second_sync_lands_within_15_to_25_seconds():
    gaps = set()
    for seed in range(40):
        clock = Clock()
        e = _engine(load_config(), clock, jitter_rng=random.Random(seed))
        assert NOON <= e.next_sync_at <= NOON + 10
        clock.now = e.next_sync_at
        e.tick()
        gap = e.next_sync_at - clock.now
        assert 15 <= gap <= 25
        gaps.add(gap)
    assert len(gaps) > 5                                                # 真的错开了


def test_full_refresh_is_time_based_not_per_round():
    """15 秒一轮时不能每 6 轮（1 分半）就把所有作品的评论重拉一遍：约每 6 分钟一次，和以前差不多。"""
    clock = Clock()
    e = _engine(load_config(), clock)
    forced = []
    real = e._sync

    def spy(now, force):
        forced.append((now, force))
        return real(now, force)
    e._sync = spy
    e.tick()                                                            # 启动后第一次
    for _ in range(59):                                                 # 一共 60 轮 × 15 秒 = 15 分钟
        clock.now = e.next_sync_at
        e.tick()
    times = [t for t, f in forced if f]
    assert len(forced) == 60
    assert times[0] == NOON                                             # 启动后第一次是全量
    assert 2 <= len(times) <= 4, times                                  # 15 分钟里大约 3 次
    assert all(b - a >= 300 for a, b in zip(times, times[1:])), times
    # 间隔调大（60 秒以上）时照旧每 6 轮一次
    clock = Clock()
    slow = _engine(cfg_for("review", interval=5), clock)
    assert slow._full_every(300) == 6 and slow._full_every(60) == 6 and slow._full_every(15) == 24


# ======================= 同步：作品资料没变就不写 =======================

def test_unchanged_posts_are_not_rewritten():
    client, store, cfg = Farm(posts=5, per=3), Store(), load_config()
    service.sync(client, store, cfg, now=NOON)
    log = SqlLog(store.db)
    service.sync(client, store, cfg, now=NOON + 15)
    assert not [s for s in log.sql if "INTO posts" in s], log.sql       # 5 个作品都没变：一句都不写
    client.posts[2]["readCount"] = 1234                                 # 只有一个作品播放量变了
    log.clear()
    service.sync(client, store, cfg, now=NOON + 30)
    writes = [p for s, p in log.calls if "INTO posts" in s]
    assert len(writes) == 1 and "e2" in writes[0]
    assert store.get_post("e2")["read_count"] == 1234
    client.posts.append({"exportId": "e9", "commentCount": 0, "createTime": NOON, "readCount": 1,
                         "desc": {"description": "新作品"}})
    log.clear()
    service.sync(client, store, cfg, now=NOON + 45)
    assert [p for s, p in log.calls if "INTO posts" in s and "e9" in p]    # 新作品照样写进去
    assert store.get_post("e9")["title"]


# ======================= 用页面读评论的平台（小红书）：自己的同步间隔，同步前先交设置 =======================

class _PageClient(DemoClient):
    """假的小红书客户端：平台写 xiaohongshu，有 configure，记下收到的设置。"""
    platform = "xiaohongshu"

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.configured: list[dict] = []

    def configure(self, cfg):
        self.configured.append(cfg)


def _page_engine(clock, cfg=None, platform="xiaohongshu", **kw):
    """platform 写在账号资料里（和线上多账号时一样）；客户端是 _PageClient。"""
    cfg = cfg or load_config()
    client = _PageClient(NOON)
    e = Engine(Store(), cfg, client=client, completer=None, clock=clock, spawn=lambda fn: fn(),
               account={"id": 1, "platform": platform}, config_source=lambda: cfg, **kw)
    e.start(run_thread=False)
    return e, client


def test_page_based_platform_uses_its_own_interval():
    cfg = load_config()
    assert cfg["run"]["interval_seconds"] == 15 and cfg["sync"]["page_interval_seconds"] == 300
    xhs, _ = _page_engine(Clock(), cfg)
    assert xhs._interval(cfg) == 300 and xhs._interval() == 300
    for platform in ("channels", "douyin"):                             # 其余平台还是 15
        other, _ = _page_engine(Clock(), cfg, platform=platform)
        assert other._interval(cfg) == 15


def test_page_based_interval_applies_to_kuaishou():
    """快手号和小红书一样：按这个号自己的 sync.page_interval_seconds 同步，同步前收到 configure。"""
    cfg = merge_config(load_config(), {"sync": {"page_interval_seconds": 120}})
    e, client = _page_engine(Clock(), cfg, platform="kuaishou")
    assert e._interval(cfg) == 120 and e._interval() == 120
    e.tick()
    assert len(client.configured) == 1 and client.configured[0]["sync"]["page_interval_seconds"] == 120


def test_page_based_interval_never_below_60():
    cfg = merge_config(load_config(), {"sync": {"page_interval_seconds": 30}})    # 绕过设置校验硬写 30
    assert cfg["sync"]["page_interval_seconds"] == 30
    e, _ = _page_engine(Clock(), cfg)
    assert e._interval(cfg) == 60


def test_page_based_account_full_sync_every_sixth_round():
    """300 秒一轮：第 1 轮是启动后的全量，之后每 6 轮（cycle 0、6、……）一次全量。
    新楼中楼不改笔记管理页的评论数，只有这趟全量重拉才看得到。"""
    clock = Clock()
    e, client = _page_engine(clock)
    forces = []
    real = service.sync

    def spy(client_, store, cfg, **kw):
        forces.append(kw["force"])
        return real(client_, store, cfg, **kw)
    service.sync = spy
    try:
        for i in range(7):
            e.tick()
            clock.now += 300
    finally:
        service.sync = real
    assert forces == [True, False, False, False, False, False, True]


def test_engine_configures_client_before_sync():
    clock = Clock()
    e, client = _page_engine(clock)
    seen = {}
    real = service.sync

    def spy(client_, store, cfg, **kw):
        seen["configured_before"] = len(client.configured)
        return real(client_, store, cfg, **kw)
    service.sync = spy
    try:
        e.tick()
    finally:
        service.sync = real
    assert seen["configured_before"] == 1
    assert client.configured[0]["sync"]["comment_pages"] == 3


# ======================= 用页面读评论的平台：引擎不放大开页面的频率 =======================

def test_page_based_60_second_account_full_sync_every_30_rounds(monkeypatch):
    """60 秒一轮的小红书号：全量（每篇笔记都开页面重读）至少隔 30 分钟——第 1 轮全量之后，要到第 31 轮（cycle 30）
    才再全量。300 秒一轮仍是 6 轮一次（见上一个测试）；别的平台照旧。"""
    cfg = merge_config(load_config(), {"sync": {"page_interval_seconds": 60}})
    clock = Clock()
    e, _ = _page_engine(clock, cfg)
    assert e._interval() == 60 and e._full_every(60) == 30 and e._full_every(300) == 6
    other, _ = _page_engine(Clock(), cfg, platform="channels")
    assert other._full_every(300) == 6 and other._full_every(60) == 6 and other._full_every(15) == 24
    forces = []
    real = service.sync

    def spy(client_, store, cfg_, **kw):
        forces.append(kw["force"])
        return real(client_, store, cfg_, **kw)
    monkeypatch.setattr(service, "sync", spy)
    for _ in range(31):
        e.tick()
        clock.now += 60
    assert forces == [True] + [False] * 29 + [True]


@pytest.mark.parametrize("trouble", ["sync_fails", "post_missing"])
@pytest.mark.parametrize("platform,retry", [("xiaohongshu", 300), ("channels", 60), ("douyin", 60)])
def test_page_based_retry_waits_its_own_interval(monkeypatch, platform, retry, trouble):
    """同步整体失败、或有作品的评论没拉到：小红书号按这个号的同步间隔（300 秒）再试，不是 60 秒就把整轮重来
    （每轮都要开页面）；视频号、抖音照旧 60 秒内重试。"""
    cfg = merge_config(load_config(), {"run": {"interval_seconds": 300}})
    clock = Clock()
    e, _ = _page_engine(clock, cfg, platform=platform)
    assert e._interval() == 300
    real = service.sync

    def spy(client_, store, cfg_, **kw):
        if trouble == "sync_fails":
            raise ChannelsError("网络错误")
        return dict(real(client_, store, cfg_, **kw), failed=["e1"], error="读不到", error_code=None)
    monkeypatch.setattr(service, "sync", spy)
    e.tick()
    assert e.last_sync_at == NOON
    assert ("网络错误" if trouble == "sync_fails" else "没拉到") in e.last_error
    assert e.next_sync_at == NOON + retry
