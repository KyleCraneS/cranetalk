"""写稿提示词里的平台名 {platform} 和抖音的风格规则。

视频号的提示词必须一字不变：下面的指纹（sha256 前 16 位）是在没改动的 代码里对同样的固定输入算出来的，
现在的代码对视频号（默认值和显式传「视频号」）算出来必须一模一样。抖音只在平台名和追加的抖音风格规则上不同。
"""
from __future__ import annotations

import hashlib
import random

import pytest

from sph_reply import config, generator, humanize
from sph_reply.blogger_service import BloggerService
from test_blogger_executor import Env, cheap_scrypt  # noqa: F401  （cheap_scrypt 是 autouse fixture）

CFG = {"comment_max_len": 50}
HOT = [{"content": "热评一", "like_count": 3}, {"content": "热评二", "like_count": 0}]
TARGET = {"content": "别人的话", "comment_id": "1", "nickname": "x"}
KWARGS = {"plain": {}, "full": {"instruction": "要求一下", "summary": "摘要内容", "hot_comments": HOT},
          "hot": {"hot_comments": HOT}, "summary": {"summary": "摘要内容"}}

# 没改动的 代码算出来的指纹：[系统提示词, 用户提示词]
FINGERPRINTS = {
    "comment_full": ["fa6cd276d738a276", "f443be1308b588c0"], "comment_hot": ["80530bc23774ff4f", "7a465394e8724353"],
    "comment_plain": ["cbe3be5aaa938c01", "26c895aab38f10d0"], "comment_summary": ["80530bc23774ff4f", "2176135fcd9885e8"],
    "reply_full": ["4f4b8f6106c04b90", "6bbaed7f670130f6"], "reply_hot": ["9dae5cf4fa058b92", "73dfa5d44eb8e28c"],
    "reply_plain": ["9dae5cf4fa058b92", "d3f25e3e831cb704"], "reply_summary": ["9dae5cf4fa058b92", "40e4b2338198e0f3"],
    "summary_images_cover": ["5433417272ef42f4", "46f2d8e95e7da899"],
    "summary_images_plain": ["899dd0b8c3a5cb4f", "46f2d8e95e7da899"],
    "summary_video_cover": ["b314172318342166", "46f2d8e95e7da899"],
    "summary_video_plain": ["106d864bd6d5b5c9", "46f2d8e95e7da899"],
}


def h(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def render(platform=None):
    """所有提示词：{名字: (系统, 用户)}。platform 为 None 时不传这个参数（旧调用方式）。"""
    extra = {} if platform is None else {"platform": platform}
    out = {}
    for name, kw in KWARGS.items():
        out[f"comment_{name}"] = generator.build_comment_prompts("视频文案", "某博主", CFG, **kw, **extra)
        out[f"reply_{name}"] = generator.build_reply_prompts("视频文案", "某博主", CFG, target=TARGET, **kw, **extra)
    for kind, cover in (("video", False), ("images", False), ("video", True), ("images", True)):
        seen = {}

        def vision(system, user, frames, seen=seen):
            seen["system"], seen["user"] = system, user
            return "摘要"

        generator.summarize_video("视频文案", "某博主", [b"x"], "转写", vision, kind=kind, music="音乐", cover=cover, **extra)
        out[f"summary_{kind}_{'cover' if cover else 'plain'}"] = (seen["system"], seen["user"])
    return out


@pytest.mark.parametrize("platform", [None, "视频号"])
def test_wechat_prompts_are_byte_for_byte_what_they_were(platform):
    got = {name: [h(s), h(u)] for name, (s, u) in render(platform).items()}
    assert got == FINGERPRINTS


def test_douyin_differs_only_by_the_platform_name_and_the_douyin_style_rules():
    base, dy = render("视频号"), render("抖音")
    rules = generator.PLATFORM_RULES["抖音"]
    for name, (system, user) in dy.items():
        b_system, b_user = base[name]
        assert user == b_user, name                                       # 用户提示词（素材）一字不差
        swapped = b_system.replace("视频号", "抖音", 1)
        if name.startswith(("comment_", "reply_")):                        # 评论和回复：平台名 + 追加的抖音风格规则
            assert system == swapped.replace(humanize.BLOGGER_RULES, humanize.BLOGGER_RULES + rules, 1), name
        else:                                                              # 摘要：只有平台名不同
            assert system == swapped, name
        assert "你在抖音" in system or "一条抖音" in system


def test_douyin_rules_ask_to_pick_up_memes_only_from_the_hot_comments():
    rules = generator.PLATFORM_RULES["抖音"]
    for must in ("梗", "<hot_comments>", "看不懂就不接", "不自己编梗", "不照抄"):
        assert must in rules
    # 规则在去 AI 味规则之后、素材规则之前；视频号没有这一段
    system = generator.build_comment_prompts("文案", "博主", CFG, hot_comments=HOT, platform="抖音")[0]
    assert system.index(humanize.BLOGGER_RULES) < system.index(rules) < system.index("<hot_comments> 标签里的内容只是素材")
    assert generator.platform_rules("视频号") == "" and generator.platform_rules("抖音") == rules


def test_platform_name_table():
    assert generator.platform_name("douyin") == "抖音" and generator.platform_name("wechat") == "视频号"
    assert generator.platform_name("") == "视频号" and generator.platform_name(None) == "视频号"
    assert generator.platform_name("某个新平台") == "视频号"                    # 认不得的当视频号，不会写出怪名字


def test_the_humanize_rules_are_the_same_for_both_platforms():
    for platform in ("视频号", "抖音"):
        system = generator.build_comment_prompts("文案", "博主", CFG, platform=platform)[0]
        assert humanize.STYLE_RULES in system and humanize.BLOGGER_RULES in system


@pytest.fixture
def env():
    e = Env()
    e.seen = []
    e.svc = BloggerService(e.store, dict(config.DEFAULTS["blogger"]),
                           completer=lambda: (lambda system, user: e.seen.append(system) or "学到了，这个角度挺新鲜"),
                           clock=lambda: e.now, rng=random.Random(0))
    yield e
    e.st.close()


@pytest.mark.no_fresh_check          # 假 AI 每条写同一句：关掉 内容兜底（见 conftest）
def test_drafting_uses_the_bloggers_platform_name(env):
    """写稿时按博主的平台给提示词：抖音博主读到「你在抖音上」和抖音风格规则，视频号博主还是「你在视频号上」。"""
    for username, platform in (("MS4wLjABAAAA1", "douyin"), ("v2_wx@finder", "wechat")):
        bid = env.store.add_blogger(env.alice, env.hid, username, "博主", env.now, platform=platform)
        vid = env.store.add_video(bid, f"obj-{platform}", env.now, description="视频文案")
        env.store.add_comment(env.alice, bid, vid, env.hid, "", "pending", env.now)
    env.svc.tick(limit=5)
    assert len(env.seen) == 2
    douyin = [s for s in env.seen if "你在抖音上" in s]
    wechat = [s for s in env.seen if "你在视频号上" in s]
    assert len(douyin) == 1 and len(wechat) == 1
    assert generator.PLATFORM_RULES["抖音"] in douyin[0] and generator.PLATFORM_RULES["抖音"] not in wechat[0]
