"""服务器执行者做素材任务（第一批：只读热评和一行播放诊断）：真的库和 BloggerService，假的抖音客户端。"""
from __future__ import annotations

import json
import random

import pytest

from sph_reply import config
from sph_reply.blogger_executor import ServerExecutor
from sph_reply.blogger_service import BloggerService
from sph_reply.client import AuthExpired, ChannelsError
from sph_reply.platforms.douyin_web import CaptchaError
from test_blogger_executor import NOON, Env, FakeClient, cheap_scrypt  # noqa: F401  （cheap_scrypt 是 autouse fixture）

DIAG = "下载诊断：av=无；没装 PyAV，不拆视频"


class MaterialClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.collected, self.collect_error = [], None
        self.result = {"kind": "video", "frames": [], "audio": b"", "audio_format": "", "duration": 0, "music": "",
                       "comments": [{"content": "说得对", "like_count": 3}], "used": ["comments"], "note": DIAG}

    def collect_material(self, aweme_id, want_audio=False, work_dir=None):
        self.collected.append((aweme_id, want_audio, work_dir))
        if self.collect_error:
            raise self.collect_error
        return dict(self.result)


@pytest.fixture
def env(tmp_path):
    e = Env()
    e.logs = []
    # 平台开着「读视频」（有素材目录和看图的 AI）：才会派素材任务，写稿才会等素材
    e.svc = BloggerService(e.store, dict(config.DEFAULTS["blogger"]), completer=lambda: None, clock=lambda: e.now,
                           rng=random.Random(0), material_dir=tmp_path / "material", vision=lambda: object(),
                           log=lambda level, msg: e.logs.append(msg))
    e.client = MaterialClient()
    e.exe = ServerExecutor(e.svc, e.store, {"server_douyin": lambda h: e.client}, clock=lambda: e.now)
    e.store.update_blogger(e.bid, nickname="某博主")           # 名字已有：不让读名字抢在前面
    vid = e.store.add_video(e.bid, "7500001", e.now, description="视频文案", published_at=e.now)
    e.store.add_comment(e.alice, e.bid, vid, e.hid, "", "pending", e.now)
    e.vid = vid
    yield e
    e.st.close()


def video(e):
    return e.st.db.one(f"SELECT * FROM {e.st.db.t('blog_videos')} WHERE id = ?", (e.vid,))


def test_material_task_hands_in_hot_comments_and_the_play_diagnostic(env):
    env.exe.step(env.helper())
    assert env.client.collected == [("7500001", False, env.svc.material_dir)]          # 素材目录交给客户端放临时文件
    v = video(env)
    assert v["material_status"] == "fallback"                   # 没有截图和音频：热评存库，走 fallback
    assert v["material_used"] == "comments" and v["material_note"] == DIAG
    assert json.loads(v["hot_comments"]) == [{"content": "说得对", "like_count": 3}]
    assert env.helper()["material_cap"] == 1 and env.helper()["cert_trusted"] == 1


def test_diagnostic_is_also_logged_as_an_event(env):
    env.exe.step(env.helper())
    assert any("下载诊断" in m and "av=无" in m for m in env.logs)


def test_the_diagnostic_never_reaches_the_ai_prompt(env):
    """素材说明（含下载诊断）只在页面上给人看，不会进写稿提示词：写稿用的是热评和摘要。"""
    from sph_reply import generator
    cfg = {"comment_max_len": 50}
    system, user = generator.build_comment_prompts("视频文案", "某博主", cfg, summary="",
                                                   hot_comments=[{"content": "说得对", "like_count": 3}])
    assert "下载诊断" not in system and "下载诊断" not in user and "说得对" in user


def test_material_failure_hands_in_an_empty_result_instead_of_sticking_in_busy(env):
    env.client.collect_error = ChannelsError("没读到这个视频的评论")
    env.exe.step(env.helper())
    v = video(env)
    assert v["material_status"] == "fallback" and "没读到这个视频的评论" in v["material_note"]
    assert env.helper()["status"] == "active" and int(env.helper()["paused_until"]) == 0


def test_unexpected_error_in_material_is_contained(env):
    env.client.collect_error = RuntimeError("boom")
    env.exe.step(env.helper())
    assert video(env)["material_status"] == "fallback"


def test_captcha_in_material_pauses_and_still_hands_in(env):
    env.client.collect_error = CaptchaError()
    wait = env.exe.step(env.helper())
    h = env.helper()
    assert h["comment_ready"] == 0 and int(h["paused_until"]) > env.now and wait > 0
    assert video(env)["material_status"] == "fallback"


def test_login_lost_in_material_flags_login_and_hands_in(env):
    env.client.collect_error = AuthExpired("登录失效")
    env.exe.step(env.helper())
    assert env.helper()["cert_trusted"] == 0 and video(env)["material_status"] == "fallback"


def test_comment_drafting_waits_for_the_material_then_uses_the_hot_comments(env):
    """写稿等素材（这台执行者会收素材）；素材交回后，热评进写稿用的数据。"""
    env.store.set_material_cap(env.hid, True)                    # 这台执行者会收素材（第一次轮询时记下）
    rows = env.store.pending_for_drafting(5, env.now, wait_seconds=3600, reading=True)
    assert rows == []                                            # 素材还没读：先不写
    env.exe.step(env.helper())
    rows = env.store.pending_for_drafting(5, env.now, wait_seconds=3600, reading=True)
    assert len(rows) == 1 and json.loads(rows[0]["hot_comments"])[0]["content"] == "说得对"


def test_client_without_collect_material_gets_no_material_task(env):
    class Plain(FakeClient):
        pass

    plain = Plain()
    env.exe.clients = {"server_douyin": lambda h: plain}
    env.exe.step(env.helper())
    assert video(env)["material_status"] == "wait"                # 没派给它
    assert plain.scanned                                          # 照常看主页


def test_at_most_material_per_hour_tasks(env):
    env.store.update_helper(env.hid, material_per_hour=1)
    vid2 = env.store.add_video(env.bid, "7500002", env.now, description="第二个", published_at=env.now - 5)
    env.store.add_comment(env.alice, env.bid, vid2, env.hid, "", "pending", env.now)
    env.exe.step(env.helper())
    env.exe.step(env.helper())
    assert len(env.client.collected) == 1                         # 这个小时只读 1 个


def test_frames_and_audio_go_through_material_result_into_the_material_dir(env):
    jpeg = bytes([0xFF, 0xD8, 0xFF])
    env.client.result = {**env.client.result, "frames": [jpeg + b"1" * 50, jpeg + b"2" * 50],
                         "audio": bytes([0, 0, 0, 0x18]) + b"ftyp" + b"a" * 40, "audio_format": "m4a", "duration": 229,
                         "used": ["frames", "audio", "comments"], "note": "下载诊断：av=有；画面 2 张"}
    env.exe.step(env.helper())
    v = video(env)
    assert v["material_status"] == "uploaded" and v["material_used"] == "frames,audio,comments"   # 和视频号同一个流程
    folder = env.svc.material_dir / str(env.vid)
    assert sorted(p.name for p in folder.iterdir()) == ["audio.m4a", "frame_00.jpg", "frame_01.jpg", "meta.json"]


def test_want_audio_is_off_by_default_even_when_the_platform_asks_for_it(env):
    env.svc.transcriber = lambda: object()                       # 平台配了语音识别：任务里 want_audio 为真
    env.exe.step(env.helper())
    assert env.client.collected[0][1] is False                   # 但 server_audio 默认关：不下音频


def test_want_audio_follows_the_server_audio_setting(env):
    env.svc.transcriber = lambda: object()
    env.svc.cfg["server_audio"] = True
    env.exe.step(env.helper())
    assert env.client.collected[0][1] is True
    assert config.DEFAULTS["blogger"]["server_audio"] is False   # 默认值写死是关


def test_server_audio_on_without_a_transcriber_still_does_not_ask_for_audio(env):
    env.svc.cfg["server_audio"] = True                           # 平台没配语音识别：任务里 want_audio 为假
    env.exe.step(env.helper())
    assert env.client.collected[0][1] is False


def test_material_passes_caption(env, monkeypatch):
    """小红书：客户端交回的笔记正文（caption）原样交给 service.material_result。"""
    seen = []
    real = env.svc.material_result

    def spy(*a, **k):
        seen.append(k.get("caption"))
        return real(*a, **k)

    monkeypatch.setattr(env.svc, "material_result", spy)
    env.client.result["caption"] = "笔记正文 一段"
    env.exe.step(env.helper())
    assert seen == ["笔记正文 一段"]
    assert video(env)["summary"] == "笔记正文：笔记正文 一段"          # 没有画面：正文当摘要
    env.client.result.pop("caption")
    env.client.collect_error = ChannelsError("没读到")
    seen.clear()
    vid = env.store.add_video(env.bid, "7500002", env.now, description="视频文案", published_at=env.now)
    env.store.add_comment(env.alice, env.bid, vid, env.hid, "", "pending", env.now)
    env.exe.step(env.helper())
    assert seen == [""]                                                 # 读失败：caption 是空串
