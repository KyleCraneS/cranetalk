"""设置分层、平台人设、校验（纯函数，不碰数据库）。"""
import copy

import pytest

from sph_reply import config as C


def test_later_layers_win():
    file_cfg = {"reply": {"mode": "review", "max_chars": 60, "delay_minutes": 10},
                "limits": {"per_hour": 20}}
    user = {"reply": {"max_chars": 80, "delay_minutes": 15}, "limits": {"per_hour": 30}}
    platform = {"reply": {"max_chars": 90}}
    account = {"reply": {"max_chars": 100}}
    cfg = C.effective_config(file_cfg, [user, platform, account])
    assert cfg["reply"]["max_chars"] == 100        # account 盖过 platform
    assert cfg["reply"]["delay_minutes"] == 15     # user 盖过 file_cfg，其他层没动它
    assert cfg["reply"]["mode"] == "review"        # 巢狀鍵逐項合併，不整段覆蓋
    assert cfg["limits"]["per_hour"] == 30
    assert cfg["sync"] == C.DEFAULTS["sync"]       # 完整设置，含默认值


def test_platform_beats_user():
    cfg = C.effective_config({}, [{"reply": {"persona": "用户层人设"}}, {"reply": {"persona": "平台层人设"}}])
    assert cfg["reply"]["persona"] == "平台层人设"


def test_removing_an_override_falls_back():
    user = {"reply": {"max_chars": 80}}
    account = {"reply": {"max_chars": 100}}
    assert C.effective_config({}, [user, account])["reply"]["max_chars"] == 100
    assert C.effective_config({}, [user, {"reply": {}}])["reply"]["max_chars"] == 80
    assert C.effective_config({}, [{}, {}])["reply"]["max_chars"] == C.DEFAULTS["reply"]["max_chars"]


def test_effective_config_does_not_mutate_inputs():
    file_cfg = {"reply": {"banned_words": ["a"]}}
    layer = {"reply": {"banned_words": ["b"], "max_chars": 70}}
    f0, l0 = copy.deepcopy(file_cfg), copy.deepcopy(layer)
    cfg = C.effective_config(file_cfg, [layer])
    cfg["reply"]["banned_words"].append("x")
    assert file_cfg == f0 and layer == l0
    assert C.DEFAULTS["reply"]["banned_words"] == []


def test_platform_personas_exist():
    assert set(C.DEFAULT_PERSONAS) == set(C.PLATFORMS)
    assert list(C.PLATFORMS.items()) == [("channels", "视频号"), ("douyin", "抖音"), ("kuaishou", "快手"),
                                         ("xiaohongshu", "小红书"), ("bilibili", "哔哩哔哩"), ("heybox", "小黑盒"),
                                         ("taobao", "淘宝")]
    assert C.ENABLED_PLATFORMS == ("channels",)
    assert C.DEFAULT_PERSONAS["channels"] == C.DEFAULTS["reply"]["persona"]
    assert C.DEFAULT_PERSONAS["douyin"] == (
        "你是这个抖音号的运营者本人，说话轻快、简短，像朋友聊天一样顺着评论的梗接话，"
        "可以适当用网络流行语，但不阴阳怪气。")
    assert C.DEFAULT_PERSONAS["taobao"] == (
        "你是这家淘宝店的客服，称呼买家为“亲”，语气礼貌耐心，回答围绕商品、发货和售后；"
        "不确定的信息不要编，涉及退款、投诉、物流纠纷时请转人工。")
    assert C.DEFAULT_PERSONAS["kuaishou"] == (
        "你是这个快手号的运营者本人，说话接地气、热情直爽，像老铁之间唠嗑一样回复评论，"
        "多用口语，不油腻、不夸张。")
    assert C.DEFAULT_PERSONAS["xiaohongshu"] == (
        "你是这个小红书号的博主本人，语气真诚亲切，像朋友分享经验一样回复评论，"
        "不硬广、不引导私下交易。")      # 去 AI 味：不再请 AI 加 emoji


def test_account_patch_rejects_keys_outside_the_allowed_list():
    with pytest.raises(ValueError, match="不能单独设置"):
        C.validate_account_patch({"notify": {"webhook_url": "http://x.com"}})
    with pytest.raises(ValueError, match="不能单独设置"):
        C.validate_account_patch({"reply": {"fallback_templates": ["a"]}})
    with pytest.raises(ValueError, match="不能单独设置"):
        C.validate_account_patch({"sync": {"max_posts": 5}})


def test_account_patch_accepts_allowed_keys_and_checks_values():
    for key in C.ACCOUNT_EDITABLE:
        assert "." in key
    out = C.validate_account_patch({"reply": {"mode": "auto", "banned_words": "a，b"},
                                    "limits": {"per_hour": "5"}})
    assert out == {"reply": {"mode": "auto", "banned_words": ["a", "b"]}, "limits": {"per_hour": 5}}
    with pytest.raises(ValueError, match="回复模式"):
        C.validate_account_patch({"reply": {"mode": "bogus"}})
    with pytest.raises(ValueError):
        C.validate_account_patch("nope")


def test_user_patch_matches_existing_patch_rules():
    patch = {"notify": {"webhook_url": "https://x.com/h"}, "sync": {"max_posts": "5"}}
    assert C.validate_user_patch(patch, admin=True) == C.validate_patch(patch)
    with pytest.raises(ValueError, match="只有管理员能改同步频率"):         # 总审修正 12：成员不能改
        C.validate_user_patch(patch)
    assert C.validate_user_patch({"notify": {"webhook_url": "https://x.com/h"}}) == \
        {"notify": {"webhook_url": "https://x.com/h"}}
    with pytest.raises(ValueError, match="不能修改的设置"):
        C.validate_user_patch({"web": {"port": 1}})


def test_persona_length_is_checked():
    for bad in ("好", "好" * 2001, "  好  ", ""):
        with pytest.raises(ValueError):
            C.validate_persona(bad)
    with pytest.raises(ValueError):
        C.validate_persona(5)
    assert C.validate_persona("好的") == "好的"
    assert C.validate_persona("好" * 2000) == "好" * 2000


def test_new_defaults_exist():
    d = C.DEFAULTS
    assert d["db"] == {"backend": "sqlite", "host": "", "port": 3306, "user": "",
                       "database": "sph_reply", "password_file": "data/secrets/db_password.dpapi",
                       "table_prefix": ""}
    assert d["secrets"] == {"key_file": "data/secrets/session.key"}
    assert d["auth"]["bootstrap_file"] == "data/secrets/admin.dpapi"
    assert d["auth"]["session_days"] == 14
    assert "api_key_file" in d["ai"]
    assert "allow_ips" not in d["web"]


def test_config_toml_keeps_sqlite_backend():
    cfg = C.load_config("config.toml")
    assert cfg["db"]["backend"] == "sqlite"
    assert cfg["auth"]["session_days"] == 14


def test_new_sync_keys_have_defaults_and_checks():
    p = C.validate_account_patch({"sync": {"page_interval_seconds": 300, "comment_pages": 3,
                                                "reply_sub_comments": True}})
    assert p["sync"] == {"page_interval_seconds": 300, "comment_pages": 3, "reply_sub_comments": True}
    for bad in ({"page_interval_seconds": 59}, {"page_interval_seconds": 7201}, {"comment_pages": 0},
                {"comment_pages": 11}, {"reply_sub_comments": "yes"}):
        with pytest.raises(ValueError):
            C.validate_account_patch({"sync": bad})
