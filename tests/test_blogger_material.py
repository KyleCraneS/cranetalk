"""读懂视频再评论：平台服务（派素材任务、收素材、写摘要、清理残留、写稿用摘要和热评）。

假时钟、假 vision、假 transcriber、假 completer，素材目录用 tmp_path，不连网、不连线上数据库。
"""
import json
import random
import threading
import time

import pytest

from sph_reply import auth, config
from sph_reply.blogger_service import BloggerService, MaterialLate, NotYours
from sph_reply.blogger_store import BloggerStore
from sph_reply.store import Storage
from sph_reply.users import UserService

pytestmark = pytest.mark.no_fresh_check   # 假 AI 每条写同一句：关掉 内容兜底（见 conftest）

# 本地时间 2027-01-15 14:00（评论博主没有静默时段）
NOON = int(time.mktime((2027, 1, 15, 14, 0, 0, 0, 0, -1)))
HOUR = 3600
CAPS = frozenset({"material"})
JPEG = b"\xff\xd8\xff\xe0" + b"fake-jpeg" * 4
M4A = b"\x00\x00\x00\x18ftypM4A " + b"fake-audio" * 4
HOT = [{"content": "火候讲得太细了，收藏", "like_count": 12}, {"content": "老张的红烧肉我做过三次", "like_count": 3}]
SUMMARY = "博主在厨房做红烧肉，边做边讲火候，最后展示成品。"
TRANSCRIPT = "大家好，今天教大家做红烧肉，先把五花肉焯水"
REPLY = "看着就香，火候讲得真清楚"


@pytest.fixture(autouse=True)
def cheap_scrypt(monkeypatch):
    monkeypatch.setattr(auth, "SCRYPT", {"n": 2 ** 8, "r": 8, "p": 1})


def at(hour: int) -> int:
    return int(time.mktime((2027, 1, 15, hour, 0, 0, 0, 0, -1)))


class Env:
    def __init__(self, tmp_path):
        self.now = NOON
        self.root = tmp_path / "material"
        self.prompts: list[tuple[str, str]] = []          # completer 收到的 (system, user)
        self.seen: list[tuple[str, str, list[bytes]]] = []  # vision 收到的
        self.heard: list[tuple[bytes, str]] = []          # transcriber 收到的
        self.summary = SUMMARY
        self.vision_on = True
        self.asr_on = True
        self.vision_error: Exception | None = None
        self.asr_error: Exception | None = None
        self.logs: list[tuple[str, str]] = []
        self.st = Storage.sqlite()
        self.users = UserService(self.st, clock=lambda: self.now)
        self.alice = self.users.add_user("alice", "alice-pass-1")
        self.bob = self.users.add_user("bob", "bob-pass-123")
        self.store = BloggerStore(self.st.db)
        self.cfg = dict(config.DEFAULTS["blogger"])
        self.svc = self.make_service()
        self.helper = self.new_helper(self.alice)
        self.blogger = self.store.add_blogger(self.alice["id"], self.helper["id"], "v2_blogger", "老张", NOON - 100,
                                              auto_send=0)
        self.store.update_blogger(self.blogger, next_scan_at=NOON + 10 ** 7)    # 不到期，免得扫描抢先

    def make_service(self):
        return BloggerService(self.store, self.cfg, completer=self._completer, clock=lambda: self.now,
                              rng=random.Random(0), log=lambda lv, msg: self.logs.append((lv, msg)),
                              material_dir=self.root, vision=self._vision, transcriber=self._transcriber)

    def _completer(self):
        def call(system, user):
            self.prompts.append((system, user))
            return REPLY
        return call

    def _vision(self):
        if not self.vision_on:
            return None

        def see(system, user, images):
            self.seen.append((system, user, list(images)))
            if self.vision_error:
                raise self.vision_error
            return self.summary
        return see

    def _transcriber(self):
        if not self.asr_on:
            return None

        def hear(audio, filename):
            self.heard.append((audio, filename))
            if self.asr_error:
                raise self.asr_error
            return TRANSCRIPT
        return hear

    def new_helper(self, owner):
        started = self.svc.start_pairing(owner["id"], "电脑")
        self.svc.pair(started["code"], "PC", "0.1.0")
        self.store.update_helper(started["helper_id"], page_ready=1, last_seen_at=self.now, auto_enabled=1,
                                 wechat_running=1, wechat_version="4.1.13.65", self_username="v2_me",
                                 cert_trusted=1, comment_ready=1)
        return self.store.get_helper(started["helper_id"])

    def h(self, helper=None):
        return self.store.get_helper((helper or self.helper)["id"])

    def new_video(self, oid="o1", published=None, desc="今天讲讲怎么做红烧肉"):
        """扫描上报一条新视频：入库、排一条 pending 评论。返回视频 id。"""
        self.svc.scan_result(self.h(), self.blogger, ok=True, videos=[
            {"object_id": oid, "nonce_id": "n-" + oid, "description": desc,
             "published_at": self.now - 60 if published is None else published}])
        return self.store.video_by_object(self.blogger, oid)["id"]

    def next(self, caps=CAPS, helper=None):
        return self.svc.next_task(self.h(helper), caps)

    def upload(self, vid, *, helper=None, frames=None, audio=M4A, audio_format="m4a", comments=None,
               used=None, kind="video", music="", note="", ok=True, duration=42, reply_candidates=None):
        frames = [JPEG] * 3 if frames is None else frames
        comments = HOT if comments is None else comments
        if used is None:
            used = ["frames"] + (["audio"] if audio else []) + (["comments"] if comments else [])
        return self.svc.material_result(self.h(helper), vid, ok=ok, kind=kind, frames=frames, audio=audio,
                                        audio_format=audio_format, duration=duration, music=music,
                                        comments=comments, used=used, note=note,
                                        **({} if reply_candidates is None else {"reply_candidates": reply_candidates}))

    def video(self, vid):
        return self.store.db.one(f"SELECT * FROM {self.st.db.t('blog_videos')} WHERE id = ?", (vid,))

    def comment_of(self, vid):
        return self.store.db.one(f"SELECT * FROM {self.st.db.t('blog_comments')} WHERE video_id = ?", (vid,))

    def entries(self):
        return sorted(p.name for p in self.root.iterdir()) if self.root.exists() else []


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.st.close()


# ---- 派素材任务 ----

def test_material_task_only_for_capable_helper(env):
    vid = env.new_video()
    assert env.next(caps=frozenset())["kind"] != "material"            # 旧小助手：没声明能力
    assert env.h()["material_cap"] == 0
    env.cfg["read_video"] = False                                       # 关掉读视频
    assert env.next()["kind"] != "material"
    env.cfg["read_video"] = True
    env.vision_on = False                                               # 没配置看图的 AI
    assert env.next()["kind"] != "material"
    env.vision_on = True
    env.store.update_helper(env.helper["id"], paused_until=NOON + 60, pause_reason="风控")   # 暂停中
    assert env.next()["kind"] == "idle"
    env.store.update_helper(env.helper["id"], paused_until=0, pause_reason="")
    env.store.update_helper(env.helper["id"], page_ready=0)            # 环境没就绪
    assert env.next()["kind"] == "idle"
    env.store.update_helper(env.helper["id"], page_ready=1)
    assert env.video(vid)["material_status"] == "wait"                 # 上面都没有派出去

    env.store.update_helper(env.helper["id"], material_per_hour=1)      # 每台电脑各自设
    first = env.next()
    assert first["kind"] == "material" and first["video_id"] == vid
    second = env.new_video("o2")
    assert env.next()["kind"] != "material"                             # 已有一个 busy：同时只收集 1 个
    env.upload(vid)                                                     # 交回 → 不再 busy
    assert env.next()["kind"] != "material"                             # 这一小时已经派满 1 个
    assert env.video(second)["material_status"] == "wait"
    env.now = NOON + HOUR                                               # 下一小时
    t = env.next()
    assert t["kind"] == "material" and t["video_id"] == second


@pytest.mark.parametrize("hour", [23, 3])
def test_material_task_any_hour(env, hour):
    """评论博主没有静默时段，深夜也照样派读视频的任务（以前 22:00–8:00 不派）。"""
    vid = env.new_video()
    env.now = at(hour)
    t = env.next()
    assert t["kind"] == "material" and t["video_id"] == vid


def test_one_material_at_a_time_per_helper(env):
    """每台小助手同时只收集 1 个。每小时次数留得很宽，第二次领任务确实走到「已有 busy」这一关，
    而不是被每小时上限先挡下。"""
    env.cfg["material_per_hour"] = 100
    first = env.new_video("o1")
    t = env.next()
    assert t["kind"] == "material" and t["video_id"] == first
    second = env.new_video("o2")
    for _ in range(3):
        assert env.next()["kind"] != "material"                         # 第一个还在 busy：不派第二个
    assert env.video(first)["material_status"] == "busy"
    assert env.video(second)["material_status"] == "wait"
    env.upload(first)                                                   # 交回 → 不再 busy
    t = env.next()
    assert t["kind"] == "material" and t["video_id"] == second          # 同一小时里马上派下一个


def test_drafting_does_not_wait_when_reading_off(env):
    env.cfg["read_video"] = False
    vid = env.new_video("o1")
    assert env.next()["kind"] != "material"
    assert env.h()["material_cap"] == 1                                 # 能力照样记下
    assert env.svc.tick() == 1 and env.comment_of(vid)["status"] == "drafted"   # 不读视频：立刻写稿

    env.cfg["read_video"] = True
    env.vision_on = False                                               # 读视频开着，但没有看图的 AI
    vid2 = env.new_video("o2")
    assert env.next()["kind"] != "material"
    assert env.svc.tick() == 1 and env.comment_of(vid2)["status"] == "drafted"

    env.vision_on = True                                                # 对照：都开着时要等素材
    vid3 = env.new_video("o3")
    assert env.svc.tick() == 0 and env.comment_of(vid3)["status"] == "pending"
    env.now += 6 * HOUR + 1                                             # 等满 6 小时照样写
    assert env.svc.tick() == 1 and env.comment_of(vid3)["status"] == "drafted"
    assert env.prompts[-1][1].count("<video_summary>") == 0


def test_redraft_reuses_stored_summary(env):
    vid = env.new_video()
    assert env.next()["kind"] == "material"
    env.upload(vid)
    assert env.svc.process_materials() == 1
    assert env.svc.tick() == 1
    cid = env.comment_of(vid)["id"]
    assert env.comment_of(vid)["status"] == "drafted"
    # 评论改回 pending 重写：不再派素材任务，直接用存好的摘要和热评
    assert env.store.transition_comment(cid, "drafted", "pending") is True
    assert env.next()["kind"] != "material"
    assert env.svc.tick() == 1 and env.comment_of(vid)["status"] == "drafted"
    assert len(env.seen) == 1                                           # 没有再看一次图
    system, user = env.prompts[-1]
    assert "<video_summary>" in user and SUMMARY in user and "火候讲得太细了" in user


def test_material_task_payload(env):
    vid = env.new_video("o1")
    t = env.next()
    assert t == {"kind": "material", "video_id": vid, "object_id": "o1", "nonce_id": "n-o1",
                 "username": "v2_blogger", "published_at": NOON - 60, "want_audio": True}
    v = env.video(vid)
    assert (v["material_status"], v["material_tries"], v["material_at"]) == ("busy", 1, NOON)
    assert env.h()["material_cap"] == 1
    env.upload(vid)
    env.asr_on = False                                                  # 没配置语音识别：不要音轨
    vid2 = env.new_video("o2")
    t2 = env.next()
    assert t2["video_id"] == vid2 and t2["want_audio"] is False


def test_material_result_rejects_late_or_foreign_upload(env):
    vid = env.new_video("o1")
    with pytest.raises(MaterialLate):                                   # 还没派出（wait）
        env.upload(vid)
    assert env.next()["kind"] == "material"
    bob_helper = env.new_helper(env.bob)
    alice_other = env.new_helper(env.alice)
    with pytest.raises(NotYours):                                       # 别人的小助手
        env.upload(vid, helper=bob_helper)
    with pytest.raises(NotYours):                                       # 同一个人的另一台电脑，博主不归它
        env.upload(vid, helper=alice_other)
    with pytest.raises(NotYours):                                       # 不存在的视频
        env.upload(99999)
    assert env.video(vid)["material_status"] == "busy" and env.entries() == []
    env.now += 1201
    env.svc.process_materials()                                         # 超时退回 wait
    assert env.video(vid)["material_status"] == "wait"
    with pytest.raises(MaterialLate):                                   # 迟到的上传
        env.upload(vid)
    assert env.video(vid)["material_status"] == "wait"
    assert env.entries() == [] and env.video(vid)["hot_comments"] == ""
    # 已经 ready 的也不收
    assert env.next()["kind"] == "material"
    env.upload(vid)
    env.svc.process_materials()
    assert env.video(vid)["material_status"] == "ready"
    with pytest.raises(MaterialLate):
        env.upload(vid)
    assert env.entries() == []


def test_material_result_writes_files_then_process_makes_summary(env):
    vid = env.new_video()
    assert env.next()["kind"] == "material"
    out = env.upload(vid, frames=[JPEG + b"0", JPEG + b"1", JPEG + b"2"], duration=37, note="")
    assert out["status"] == "uploaded"
    d = env.root / str(vid)
    assert sorted(p.name for p in d.iterdir()) == ["audio.m4a", "frame_00.jpg", "frame_01.jpg", "frame_02.jpg",
                                                  "meta.json"]
    assert (d / "frame_01.jpg").read_bytes() == JPEG + b"1" and (d / "audio.m4a").read_bytes() == M4A
    meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
    assert meta["comments"] == HOT and meta["used"] == ["frames", "audio", "comments"]
    assert meta["duration"] == 37 and meta["kind"] == "video" and meta["music"] == ""
    assert env.video(vid)["material_status"] == "uploaded"

    assert env.svc.process_materials() == 1
    v = env.video(vid)
    assert v["material_status"] == "ready" and v["summary"] == SUMMARY
    assert v["material_used"] == "frames,audio,comments"
    assert json.loads(v["hot_comments"]) == HOT
    assert not d.exists() and env.entries() == []                      # 写完摘要就删
    assert env.heard == [(M4A, "audio.m4a")]
    system, user, images = env.seen[0]
    assert images == [JPEG + b"0", JPEG + b"1", JPEG + b"2"]            # 按顺序
    assert TRANSCRIPT in user and "今天讲讲怎么做红烧肉" in user and "老张" in user
    assert env.svc.process_materials() == 0                            # 没有要处理的了


def test_process_materials_survives_ai_failures(env):
    # 看图出错：fallback，原因写进 material_note；评论照样用文案加热评写出来
    a = env.new_video("a", published=NOON - 60)
    assert env.next()["kind"] == "material"
    env.upload(a)
    env.vision_error = RuntimeError("模型挂了 http://10.0.0.8:4000/v1")
    assert env.svc.process_materials() == 1
    v = env.video(a)
    assert v["material_status"] == "fallback" and v["summary"] == ""
    assert "看图失败" in v["material_note"] and "10.0.0.8" not in v["material_note"]   # 不把接口地址给页面
    assert v["material_used"] == "comments" and json.loads(v["hot_comments"]) == HOT
    assert not (env.root / str(a)).exists()
    assert any(lv == "warn" and "模型挂了" in msg for lv, msg in env.logs)        # 详细原因记在事件里
    assert env.svc.tick() == 1 and env.comment_of(a)["status"] == "drafted"       # 写稿没有卡住
    user = env.prompts[-1][1]
    assert "<hot_comments>" in user and "火候讲得太细了" in user and "<video_summary>" not in user

    # 语音出错：摘要照写，material_used 里没有 audio
    env.vision_error = None
    env.asr_error = RuntimeError("语音服务 503")
    b = env.new_video("b", published=NOON - 30)
    assert env.next()["kind"] == "material"
    env.upload(b)
    assert env.svc.process_materials() == 1
    v = env.video(b)
    assert v["material_status"] == "ready" and v["summary"] == SUMMARY
    assert v["material_used"] == "frames,comments" and "语音识别失败" in v["material_note"]
    assert TRANSCRIPT not in env.seen[-1][1]
    assert env.svc.tick() == 1 and env.comment_of(b)["status"] == "drafted"
    assert env.svc._ai_wait_until == 0                                  # AI 素材出错不让写稿退避


def test_platform_reasons_survive_long_helper_note(env):
    """小助手的说明写满 200 字时，平台自己的原因（语音识别失败、AI 看图失败）放在前面，不会被截掉；
    小助手的说明接在后面，合起来截到 200 字。"""
    vid = env.new_video()
    assert env.next()["kind"] == "material"
    env.upload(vid, note="小" * 200)
    env.asr_error = RuntimeError("语音服务 503")
    env.vision_error = RuntimeError("模型挂了")
    assert env.svc.process_materials() == 1
    note = env.video(vid)["material_note"]
    assert note.startswith("语音识别失败（RuntimeError）；AI 看图失败（RuntimeError），按文案和热评写；小")
    assert len(note) == 200 and note.endswith("小")

    # 平台没出错时只有小助手的说明，原样保留
    env.asr_error = env.vision_error = None
    vid2 = env.new_video("o2")
    assert env.next()["kind"] == "material"
    env.upload(vid2, note="音轨太长，只取前 10 分钟")
    assert env.svc.process_materials() == 1
    assert env.video(vid2)["material_note"] == "音轨太长，只取前 10 分钟"


def test_process_materials_keeps_uploaded_when_ai_quota_used_up(env):
    env.store.update_helper(env.helper["id"], ai_per_hour=1)            # 次数按电脑算
    vid = env.new_video()
    assert env.next()["kind"] == "material"
    env.upload(vid)
    assert env.svc._ai_quota.take(env.helper["id"], 1) is True          # 这台电脑这一小时的 AI 次数先用掉
    assert env.svc.process_materials() == 0
    assert env.video(vid)["material_status"] == "uploaded"              # 留着等下一轮，不改成 fallback
    assert (env.root / str(vid)).exists() and env.seen == []
    env.now += HOUR + 1
    assert env.svc.process_materials() == 1 and env.video(vid)["material_status"] == "ready"


def test_busy_timeout_retries_then_falls_back(env):
    vid = env.new_video()
    assert env.next()["kind"] == "material"
    env.now += 1200
    env.svc.process_materials()
    assert env.video(vid)["material_status"] == "busy"                  # 正好 1200 秒（MATERIAL_TIMEOUT）：还不算超时
    env.now += 1
    env.svc.process_materials()
    assert env.video(vid)["material_status"] == "wait"                  # 第一次超时：回到 wait 再派
    t = env.next()
    assert t["kind"] == "material" and t["video_id"] == vid
    assert env.video(vid)["material_tries"] == 2
    env.now += 1201
    env.svc.process_materials()
    v = env.video(vid)
    assert v["material_status"] == "fallback" and v["material_note"] == "小助手没有交回素材"
    assert env.next()["kind"] != "material"                             # 不再收集
    assert env.svc.tick() == 1 and env.comment_of(vid)["status"] == "drafted"


def test_clean_materials_on_start(env):
    import shutil
    kept = env.new_video("kept")                                        # 已上传、目录还在
    assert env.next()["kind"] == "material"
    env.upload(kept)
    lost = env.new_video("lost")                                        # 已上传，但目录丢了
    assert env.next()["kind"] == "material"
    env.upload(lost)
    shutil.rmtree(env.root / str(lost))
    done = env.new_video("done")                                        # 状态已不是 uploaded，目录还留着
    assert env.next()["kind"] == "material"
    env.upload(done)
    assert env.store.set_material(done, "uploaded", material_status="ready") is True
    (env.root / "99999").mkdir()                                        # 不存在的视频
    (env.root / ".tmp-7-abc").mkdir()                                   # 写到一半的临时目录
    (env.root / ".tmp-7-abc" / "frame_00.jpg").write_bytes(JPEG)
    (env.root / "readme.txt").write_text("别删我", encoding="utf-8")   # 不是本程序的东西：不碰
    (env.root / "keep-me").mkdir()

    fresh = env.make_service()                                          # 平台重启
    fresh.clean_materials()
    assert env.video(kept)["material_status"] == "uploaded" and (env.root / str(kept) / "frame_00.jpg").exists()
    v = env.video(lost)
    assert v["material_status"] == "fallback" and "素材文件" in v["material_note"]
    assert json.loads(v["hot_comments"]) == HOT                         # 热评上传时已经存进库，照样能用
    assert env.video(done)["material_status"] == "ready"
    assert env.entries() == sorted([str(kept), "keep-me", "readme.txt"])

    # 素材目录不存在时自动创建
    env.root = env.root.parent / "fresh-material"
    assert not env.root.exists()
    env.make_service().clean_materials()
    assert env.root.is_dir()


def test_run_forever_cleans_materials_once(env):
    stop = threading.Event()
    cleaned, ticks = [], []
    env.svc.clean_materials = lambda: cleaned.append(1)

    def tick(limit=3):
        ticks.append(1)
        if len(ticks) >= 3:
            stop.set()
    env.svc.tick = tick
    env.svc.run_forever(stop, interval=0)
    assert cleaned == [1] and len(ticks) == 3


def test_drafting_uses_summary_and_hot_comments(env):
    vid = env.new_video()
    assert env.next()["kind"] == "material"                             # 领任务时声明了能力
    assert env.svc.tick() == 0                                          # 素材还在收集：先等
    env.upload(vid)
    assert env.svc.tick() == 1                                          # tick 先写摘要，再写稿
    v = env.video(vid)
    assert v["material_status"] == "ready" and env.comment_of(vid)["status"] == "drafted"
    system, user = env.prompts[-1]
    assert "<video_summary>" in user and SUMMARY in user
    assert "<hot_comments>" in user and "火候讲得太细了" in user and "(赞 12)" in user
    assert env.comment_of(vid)["content"] == REPLY


def test_process_image_post_passes_kind_and_music(env):
    vid = env.new_video()
    t = env.next()
    assert t["kind"] == "material"
    env.upload(vid, kind="images", music="晴天 — 周杰伦", audio=b"", audio_format="",
               used=["images", "music", "comments"])
    meta = json.loads((env.root / str(vid) / "meta.json").read_text(encoding="utf-8"))
    assert meta["kind"] == "images" and meta["music"] == "晴天 — 周杰伦"
    assert env.svc.process_materials() == 1
    system, user, images = env.seen[0]
    assert "图片作品" in system and "作品里的图片" in system
    assert "背景音乐：晴天 — 周杰伦" in user and len(images) == 3
    assert env.heard == []                                              # 图片作品没有音轨
    v = env.video(vid)
    assert v["material_status"] == "ready" and v["material_used"] == "images,music,comments"


def test_hot_comments_never_store_names(env):
    noisy = [{"content": "说得好" + "啊" * 200, "like_count": 9, "username": "wxid_secret01", "nickname": "小明同学",
              "head_url": "http://wx.qlogo.cn/abc"}] + \
            [{"content": f"第{i}条", "like_count": i, "nickname": f"路人{i}"} for i in range(30)] + \
            [{"content": "   ", "like_count": 1}, {"content": "负数赞", "like_count": -5}, "不是字典"]
    vid = env.new_video("o1")
    assert env.next()["kind"] == "material"
    env.upload(vid, comments=noisy)
    meta_text = (env.root / str(vid) / "meta.json").read_text(encoding="utf-8")
    assert "wxid_secret01" not in meta_text and "小明同学" not in meta_text and "路人" not in meta_text
    env.svc.process_materials()
    stored = json.loads(env.video(vid)["hot_comments"])
    assert len(stored) == 20 and all(set(c) == {"content", "like_count"} for c in stored)
    assert stored[0] == {"content": ("说得好" + "啊" * 200)[:100], "like_count": 9}
    raw = env.video(vid)["hot_comments"]
    assert "wxid_secret01" not in raw and "小明同学" not in raw and "路人" not in raw

    # 没有任何文件、直接退回的那条路也一样
    vid2 = env.new_video("o2")
    assert env.next()["kind"] == "material"
    out = env.upload(vid2, frames=[], audio=b"", audio_format="", comments=noisy[:3] + noisy[-2:],
                     used=["comments"], note="下载失败：HTTP 403")
    assert out["status"] == "fallback" and env.entries() == []
    v = env.video(vid2)
    stored = json.loads(v["hot_comments"])
    assert all(set(c) == {"content", "like_count"} for c in stored)
    assert {"content": "负数赞", "like_count": 0} in stored
    assert "路人" not in v["hot_comments"] and v["material_note"] == "下载失败：HTTP 403"
    assert v["material_used"] == "comments"


# ---- 补充：失败路径不留半个目录、写库校验 ----

def test_material_result_leaves_no_partial_dir_on_failure(env, monkeypatch):
    vid = env.new_video()
    assert env.next()["kind"] == "material"
    from pathlib import Path
    real = Path.write_bytes
    calls = []

    def flaky(self, data):
        calls.append(self.name)
        if len(calls) == 2:
            raise OSError("磁盘满了")
        return real(self, data)
    monkeypatch.setattr(Path, "write_bytes", flaky)
    with pytest.raises(OSError):
        env.upload(vid)
    monkeypatch.setattr(Path, "write_bytes", real)
    assert env.entries() == [] and env.video(vid)["material_status"] == "busy"

    # 写文件期间状态被超时退回：文件写好了也要删掉，回 MaterialLate
    real_set = env.store.set_material

    def timed_out(video_id, expect, **fields):
        if expect == "busy" and fields.get("material_status") == "uploaded":
            real_set(video_id, "busy", material_status="wait")
        return real_set(video_id, expect, **fields)
    monkeypatch.setattr(env.store, "set_material", timed_out)
    with pytest.raises(MaterialLate):
        env.upload(vid)
    assert env.entries() == [] and env.video(vid)["material_status"] == "wait"

    # 文件写好了、存库时数据库出错：文件也删掉，错误照样抛出
    from sph_reply.db import DatabaseError
    monkeypatch.setattr(env.store, "set_material", real_set)
    assert env.next()["kind"] == "material"

    def db_down(video_id, expect, **fields):
        raise DatabaseError("数据库连不上")
    monkeypatch.setattr(env.store, "set_material", db_down)
    with pytest.raises(DatabaseError):
        env.upload(vid)
    assert env.entries() == []


def test_material_status_and_text_fields_are_checked_before_write(env):
    vid = env.new_video()
    with pytest.raises(ValueError):
        env.svc._set_material(vid, "wait", material_status="done")       # 不认识的状态
    with pytest.raises(ValueError):
        env.svc._set_material(vid, "nope", material_status="busy")
    assert env.svc._set_material(vid, "wait", material_status="fallback", summary=None, hot_comments=None,
                                 material_note=None, material_used=None) is True
    v = env.video(vid)
    assert (v["summary"], v["hot_comments"], v["material_note"], v["material_used"]) == ("", "", "", "")
    assert env.svc._set_material(vid, "fallback", summary="长" * 500) is True
    assert env.video(vid)["summary"] == "长" * 300


def test_cover_only_material_tells_ai_it_is_a_cover(env):
    """m6：小助手只交回封面（used 里视觉素材只有 cover）时，看图提示词说明「这是视频封面」；
    有截图时照旧是「按时间顺序抽取的视频画面截图」。"""
    vid = env.new_video("o1")
    assert env.next()["kind"] == "material"
    env.upload(vid, frames=[JPEG], audio=b"", audio_format="", used=["cover", "comments"])
    assert env.svc.process_materials() == 1
    system = env.seen[-1][0]
    assert "这是视频封面" in system and "视频画面截图" not in system
    assert env.video(vid)["material_used"] == "cover,comments"

    vid2 = env.new_video("o2")
    assert env.next()["kind"] == "material"
    env.upload(vid2)                                                    # frames + audio + comments
    assert env.svc.process_materials() == 1
    system = env.seen[-1][0]
    assert "视频画面截图" in system and "这是视频封面" not in system


def test_save_failure_gives_back_ai_quota_and_backs_off(env, monkeypatch):
    """m4：写完摘要、最后存库时出错：还回 AI 次数，同一条 10 分钟内跳过（不能每 5 秒重调一次看图）；
    目录留着，退避过后再试就能写好。别的视频照常处理。"""
    from sph_reply.db import DatabaseError
    env.store.update_helper(env.helper["id"], ai_per_hour=2)
    vid = env.new_video("o1")
    assert env.next()["kind"] == "material"
    env.upload(vid)
    real_set = env.store.set_material

    def flaky(video_id, expect, **fields):
        if video_id == vid and expect == "uploaded" and env.db_down:
            raise DatabaseError("数据库连不上")
        return real_set(video_id, expect, **fields)
    env.db_down = True
    monkeypatch.setattr(env.store, "set_material", flaky)
    t0 = env.now
    assert env.svc.process_materials() == 0
    assert len(env.seen) == 1 and env.video(vid)["material_status"] == "uploaded"
    assert (env.root / str(vid)).exists()                               # 目录留着，下次再试
    assert any(lv == "warn" and "数据库连不上" in msg for lv, msg in env.logs)
    owner = env.helper["id"]
    assert env.svc._ai_quota.take(owner, 2) and env.svc._ai_quota.take(owner, 2)   # 次数还回去了：这一小时还有 2 次
    env.svc._ai_quota.give_back(owner)
    env.svc._ai_quota.give_back(owner)

    for dt in (5, 300, 599):                                            # 10 分钟内：不再调 AI
        env.now = t0 + dt
        assert env.svc.process_materials() == 0
    assert len(env.seen) == 1

    vid2 = env.new_video("o2")                                          # 别的视频不受影响
    assert env.next()["kind"] == "material"
    env.upload(vid2)
    assert env.svc.process_materials() == 1
    assert env.video(vid2)["material_status"] == "ready" and len(env.seen) == 2

    env.db_down = False
    env.now = t0 + 601
    assert env.svc.process_materials() == 1
    assert len(env.seen) == 3 and env.video(vid)["material_status"] == "ready"
    assert not (env.root / str(vid)).exists()


def test_deleted_blogger_uploaded_material_is_dropped_without_restart(env):
    """m3：删博主时正好有一条 uploaded：不用等平台重启，下一轮处理就改成 fallback 并删掉截图目录，不调 AI。"""
    vid = env.new_video("o1")
    assert env.next()["kind"] == "material"
    env.upload(vid)
    assert (env.root / str(vid)).is_dir()
    env.store.delete_blogger(env.blogger)                              # 网页「删除博主」走的就是这个
    assert env.svc.process_materials() == 0                            # 不算处理了一条（没写摘要）
    v = env.video(vid)
    assert v["material_status"] == "fallback" and v["summary"] == ""
    assert not (env.root / str(vid)).exists() and env.entries() == []
    assert env.seen == [] and env.heard == []                           # 没调看图、语音


def test_orphan_uploaded_does_not_block_others(env):
    """孤立的 uploaded 在前面也不挡后面别人的。"""
    vid = env.new_video("o1")
    assert env.next()["kind"] == "material"
    env.upload(vid)
    env.store.delete_blogger(env.blogger)
    other = env.store.add_blogger(env.alice["id"], env.helper["id"], "v2_other", "老李", env.now, auto_send=0)
    env.store.update_blogger(other, next_scan_at=env.now + 10 ** 7)
    env.blogger = other
    env.now += 10                                                       # 后上传：material_at 比孤立的那条晚
    vid2 = env.new_video("o2")
    assert env.next()["kind"] == "material"
    env.upload(vid2)
    assert env.svc.process_materials() == 1
    assert env.video(vid)["material_status"] == "fallback" and env.video(vid2)["material_status"] == "ready"
    assert env.entries() == []



# ---- 回复候选：平台只校验、截断、存储 ----

def test_clean_reply_candidates():
    from sph_reply.blogger_service import clean_reply_candidates
    assert clean_reply_candidates(None) == [] and clean_reply_candidates("x") == [] and clean_reply_candidates({}) == []
    items = [
        {"comment_id": "c1", "nickname": "n" * 80, "content": "字" * 150, "like_count": 12, "username": "v2_secret"},
        "不是字典",
        {"comment_id": "", "nickname": "缺编号", "content": "x", "like_count": 1},
        {"comment_id": 123, "nickname": "数字编号", "content": "x", "like_count": 1},
        {"nickname": "没有编号", "content": "x"},
        {"comment_id": "c2", "nickname": "小李", "content": "  好看\n好看  ", "like_count": -5},
        {"comment_id": "c3", "nickname": "小王", "content": "好", "like_count": True},
        {"comment_id": "c4", "nickname": "小赵", "content": "好", "like_count": "7"},
        {"comment_id": "c5", "nickname": "小钱", "content": "", "like_count": 3},
    ]
    out = clean_reply_candidates(items)
    assert [c["comment_id"] for c in out] == ["c1", "c2", "c3", "c4"]
    assert out[0] == {"comment_id": "c1", "nickname": "n" * 60, "content": "字" * 100, "like_count": 12}
    assert out[1]["content"] == "好看 好看" and out[1]["like_count"] == 0
    assert out[2]["like_count"] == 0 and out[3]["like_count"] == 0
    many = [{"comment_id": f"c{i}", "nickname": "n", "content": "好", "like_count": i} for i in range(25)]
    # 不再截 10 条（任务 8）：全留，按点赞从高到低
    assert [c["comment_id"] for c in clean_reply_candidates(many)] == [f"c{i}" for i in range(24, -1, -1)]


def test_material_result_stores_candidates(env):
    cands = [{"comment_id": "cm1", "nickname": "小李", "content": "火候讲得太细了，收藏", "like_count": 12},
             {"comment_id": "cm2", "nickname": "小王", "content": "我做过三次", "like_count": 3}]
    vid = env.new_video("rc")
    assert env.next()["kind"] == "material"
    env.upload(vid, reply_candidates=cands)
    assert json.loads(env.video(vid)["reply_candidates"]) == cands
    assert env.svc.process_materials() == 1                             # 写完摘要后候选还在
    v = env.video(vid)
    assert json.loads(v["reply_candidates"]) == cands
    assert json.loads(v["hot_comments"]) == HOT                         # 热评照旧，不含昵称、编号
    assert "小李" not in v["hot_comments"] and "cm1" not in v["hot_comments"]
    # 没有画面、只有热评的 fallback 路径也存
    vid2 = env.new_video("rc2")
    env.svc.next_task(env.h(), CAPS)
    env.upload(vid2, frames=[], audio=b"", audio_format="", reply_candidates=cands)
    assert env.video(vid2)["material_status"] == "fallback"
    assert json.loads(env.video(vid2)["reply_candidates"]) == cands


def test_material_without_candidates_keeps_empty(env):
    vid = env.new_video("old")
    assert env.next()["kind"] == "material"
    env.upload(vid)                                                     # 旧小助手：不带这个字段
    assert env.video(vid)["reply_candidates"] == "[]"
    env.svc.process_materials()
    assert env.video(vid)["reply_candidates"] == "[]"
    from sph_reply.blogger_service import _load_candidates
    assert _load_candidates("[]") == [] and _load_candidates(None) == [] and _load_candidates("坏的{") == []
    assert _load_candidates('[{"comment_id": "a", "nickname": "n", "content": "x", "like_count": 1}]') \
        == [{"comment_id": "a", "nickname": "n", "content": "x", "like_count": 1}]


# ---- 笔记正文（caption，小红书）----

def _upload_caption(env, vid, caption, *, frames=None, kind="images"):
    frames = [JPEG] * 2 if frames is None else frames
    used = (["images"] if frames else []) + ["comments"]
    return env.svc.material_result(env.h(), vid, ok=True, kind=kind, frames=frames, audio=b"", audio_format="",
                                   duration=0, music="", comments=HOT, used=used, note="", caption=caption)


def test_material_result_caption_in_meta(env):
    vid = env.new_video(desc="标题")
    assert env.next()["kind"] == "material"
    assert _upload_caption(env, vid, "正文 一  二\n三")["status"] == "uploaded"
    meta = json.loads((env.root / str(vid) / "meta.json").read_text(encoding="utf-8"))
    assert meta["caption"] == "正文 一 二 三"
    from sph_reply.blogger_service import MAX_CAPTION
    vid2 = env.new_video("o2", desc="标题")
    assert env.next()["kind"] == "material"
    _upload_caption(env, vid2, "长" * 2000)
    meta = json.loads((env.root / str(vid2) / "meta.json").read_text(encoding="utf-8"))
    assert MAX_CAPTION == 1000 and meta["caption"] == "长" * 1000


def test_material_result_caption_fallback_summary(env):
    vid = env.new_video(desc="标题")
    assert env.next()["kind"] == "material"
    assert _upload_caption(env, vid, "好看的  正文", frames=[])["status"] == "fallback"
    v = env.video(vid)
    assert v["material_status"] == "fallback" and v["summary"] == "笔记正文：好看的 正文"
    assert v["material_used"] == "comments" and env.entries() == []
    vid2 = env.new_video("o2", desc="标题")
    assert env.next()["kind"] == "material"
    _upload_caption(env, vid2, "长" * 1000, frames=[])
    assert env.video(vid2)["summary"] == ("笔记正文：" + "长" * 1000)[:300]


def test_process_one_caption_joined_into_description(env, monkeypatch):
    from sph_reply import blogger_service
    got = []
    real = blogger_service.generator.summarize_video

    def spy(description, *a, **k):
        got.append(description)
        return real(description, *a, **k)

    monkeypatch.setattr(blogger_service.generator, "summarize_video", spy)
    vid = env.new_video(desc="标题")
    assert env.next()["kind"] == "material"
    _upload_caption(env, vid, "正文")
    assert env.svc.process_materials() == 1
    assert got == ["标题\n正文"]
    v = env.video(vid)
    assert v["material_status"] == "ready" and v["summary"] == SUMMARY and v["material_used"] == "images,comments"


def test_process_one_caption_used_when_no_summary(env):
    vid = env.new_video(desc="标题")
    assert env.next()["kind"] == "material"
    _upload_caption(env, vid, "正文内容")
    env.summary = ""                                                    # 看图 AI 没写出摘要
    assert env.svc.process_materials() == 1
    v = env.video(vid)
    assert v["material_status"] == "fallback" and v["summary"] == "笔记正文：正文内容"
    assert v["material_used"] == "comments"                             # 图片没经由摘要用上
    # 看图出错也一样
    vid2 = env.new_video("o2", desc="标题")
    assert env.next()["kind"] == "material"
    _upload_caption(env, vid2, "第二篇")
    env.vision_error = RuntimeError("模型挂了")
    assert env.svc.process_materials() == 1
    assert env.video(vid2)["summary"] == "笔记正文：第二篇" and env.video(vid2)["material_status"] == "fallback"
    # 没配看图 AI 也一样
    vid3 = env.new_video("o3", desc="标题")
    assert env.next()["kind"] == "material"
    _upload_caption(env, vid3, "第三篇")
    env.vision_on = False
    assert env.svc.process_materials() == 1
    assert env.video(vid3)["summary"] == "笔记正文：第三篇"


def test_material_without_caption_unchanged(env, monkeypatch):
    from sph_reply import blogger_service
    got = []
    real = blogger_service.generator.summarize_video

    def spy(description, *a, **k):
        got.append(description)
        return real(description, *a, **k)

    monkeypatch.setattr(blogger_service.generator, "summarize_video", spy)
    vid = env.new_video()
    assert env.next()["kind"] == "material"
    env.upload(vid)                                                     # 别的平台：不传 caption
    meta = json.loads((env.root / str(vid) / "meta.json").read_text(encoding="utf-8"))
    assert not meta.get("caption")
    assert env.svc.process_materials() == 1
    assert got == ["今天讲讲怎么做红烧肉"] and env.video(vid)["summary"] == SUMMARY
    vid2 = env.new_video("o2")
    assert env.next()["kind"] == "material"
    _upload_caption(env, vid2, "   ", frames=[])                       # 正文只有空白：当作没有
    assert env.video(vid2)["summary"] == "" and env.video(vid2)["material_status"] == "fallback"
    vid3 = env.new_video("o3")
    assert env.next()["kind"] == "material"
    env.upload(vid3)
    env.summary = ""
    assert env.svc.process_materials() == 1
    assert env.video(vid3)["summary"] == "" and env.video(vid3)["material_status"] == "fallback"
