"""抖音「也回楼中楼里别人的回复」的账号白名单（上线前的保险）：

白名单写在服务器配置 [platforms] douyin_sub_comment_accounts（账号 id 列表）。
抖音号只认自己那一层的开关，并且要在白名单里；小红书照旧。
"""
import pytest

from sph_reply.platforms.caps import sub_comment_rows_allowed
from sph_reply.platforms.douyin import DouyinClient
from sph_reply.store import Storage
from tests.test_web_accounts import H, NOON, World

ON = {"sync": {"reply_sub_comments": True}}
KEY = "douyin_sub_comment_accounts"


def cfg(accounts=None, *, raw=None):
    platforms = {"enabled": ["channels", "douyin"]}
    if raw is not None:
        platforms[KEY] = raw
    elif accounts is not None:
        platforms[KEY] = list(accounts)
    return {"platforms": platforms}


# ---- caps 函数 ----

def test_without_the_setting_only_xiaohongshu_has_sub_comment_rows():
    assert sub_comment_rows_allowed({}, "douyin", 4) is False
    assert sub_comment_rows_allowed(cfg(), "douyin", 4) is False
    assert sub_comment_rows_allowed(cfg(), "xiaohongshu", 4) is True
    assert sub_comment_rows_allowed(cfg(), "channels", 4) is False
    assert sub_comment_rows_allowed(cfg(), "kuaishou", 4) is True


def test_douyin_needs_the_account_id_in_the_list():
    c = cfg([4])
    assert sub_comment_rows_allowed(c, "douyin", 4) is True
    assert sub_comment_rows_allowed(c, "douyin", 5) is False
    assert sub_comment_rows_allowed(c, "xiaohongshu", 5) is True      # 小红书不看白名单
    assert sub_comment_rows_allowed(c, "channels", 4) is False


def test_list_items_that_are_not_integers_are_ignored():
    for raw in (["4"], [True], [None], [4.0], ["4", True, None]):
        assert sub_comment_rows_allowed(cfg(raw=raw), "douyin", 4) is False, raw
    assert sub_comment_rows_allowed(cfg(raw=["4", True, None, 4]), "douyin", 4) is True
    assert sub_comment_rows_allowed(cfg(raw=["4", True, None, 4]), "douyin", 1) is False   # True 不当成 1


def test_a_setting_that_is_not_a_list_counts_as_empty():
    for raw in (4, "4", {"4": 1}, None, True):
        assert sub_comment_rows_allowed(cfg(raw=raw), "douyin", 4) is False, raw
    assert sub_comment_rows_allowed({"platforms": None}, "douyin", 4) is False


# ---- Store.effective_config ----

@pytest.fixture
def st():
    storage = Storage.sqlite()
    owner = storage.create_user("alice", "x", "Alice", "member", NOON)
    return storage, owner


def account(storage, platform, uid, owner):
    return storage.upsert_account(platform, uid, uid, "", NOON, owner_id=owner)[0]


def on(storage, scope):
    storage.set_setting(scope, "overrides", ON)


def effective(storage, file_cfg, aid):
    return storage.effective_config(file_cfg, aid)["sync"]["reply_sub_comments"]


def test_douyin_account_layer_true_and_in_the_list_is_on(st):
    storage, owner = st
    aid = account(storage, "douyin", "dy1", owner)
    on(storage, f"account:{aid}")
    assert effective(storage, cfg([aid]), aid) is True


def test_douyin_account_layer_true_but_not_in_the_list_is_off(st):
    storage, owner = st
    aid = account(storage, "douyin", "dy1", owner)
    on(storage, f"account:{aid}")
    assert effective(storage, cfg([aid + 100]), aid) is False
    assert effective(storage, cfg(), aid) is False


def test_douyin_user_layer_true_in_the_list_but_account_layer_unset_is_off(st):
    storage, owner = st
    aid = account(storage, "douyin", "dy1", owner)
    on(storage, f"user:{owner}")
    assert effective(storage, cfg([aid]), aid) is False


def test_douyin_user_platform_layer_true_in_the_list_but_account_layer_unset_is_off(st):
    storage, owner = st
    aid = account(storage, "douyin", "dy1", owner)
    on(storage, f"user:{owner}:platform:douyin")
    assert effective(storage, cfg([aid]), aid) is False


def test_douyin_config_toml_true_in_the_list_but_account_layer_unset_is_off(st):
    storage, owner = st
    aid = account(storage, "douyin", "dy1", owner)
    file_cfg = cfg([aid])
    file_cfg["sync"] = {"reply_sub_comments": True}
    assert effective(storage, file_cfg, aid) is False
    ownerless = storage.upsert_account("douyin", "dy2", "dy2", "", NOON)[0]      # 没有擁有者的号也一样
    file_cfg["platforms"][KEY] = [aid, ownerless]
    assert effective(storage, file_cfg, ownerless) is False


def test_douyin_account_layer_must_be_exactly_true(st):
    storage, owner = st
    aid = account(storage, "douyin", "dy1", owner)
    storage.set_setting(f"account:{aid}", "overrides", {"sync": {"reply_sub_comments": "yes"}})
    assert effective(storage, cfg([aid]), aid) is False
    storage.set_setting(f"account:{aid}", "overrides", {"sync": {"reply_sub_comments": 1}})
    assert effective(storage, cfg([aid]), aid) is False


def test_douyin_account_layer_false_wins_over_upper_layers(st):
    storage, owner = st
    aid = account(storage, "douyin", "dy1", owner)
    on(storage, f"user:{owner}")
    storage.set_setting(f"account:{aid}", "overrides", {"sync": {"reply_sub_comments": False}})
    assert effective(storage, cfg([aid]), aid) is False


def test_xiaohongshu_account_layer_true_is_on_without_the_list(st):
    storage, owner = st
    aid = account(storage, "xiaohongshu", "xhs1", owner)
    on(storage, f"account:{aid}")
    assert effective(storage, cfg(), aid) is True


def test_xiaohongshu_still_merges_layers_and_ignores_the_list(st):
    storage, owner = st
    aid = account(storage, "xiaohongshu", "xhs1", owner)
    on(storage, f"user:{owner}")
    assert effective(storage, cfg(), aid) is True
    file_cfg = cfg()
    file_cfg["sync"] = {"reply_sub_comments": True}
    other = storage.upsert_account("xiaohongshu", "xhs2", "xhs2", "", NOON, owner_id=None)[0]
    assert effective(storage, file_cfg, other) is True


def test_unlisted_douyin_client_gets_the_switch_off(st):
    """引擎每轮把 storage.effective_config 的结果交给 DouyinClient.configure（accounts.py 的 _config）。"""
    storage, owner = st
    aid = account(storage, "douyin", "dy1", owner)
    on(storage, f"account:{aid}")
    client = DouyinClient(None)
    client.configure(storage.effective_config(cfg(), aid))
    assert client.reply_sub_comments is False
    client.configure(storage.effective_config(cfg([aid]), aid))
    assert client.reply_sub_comments is True


# ---- 网页 ----

@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def put(c, aid, body):
    return c.put(f"/api/accounts/{aid}/settings", json=body, headers=H)


def test_put_true_for_a_douyin_account_outside_the_list_is_refused(w):
    c = w.client("alice")
    aid = w.storage.upsert_account("douyin", "dy1", "抖音号", "", NOON, owner_id=w.alice)[0]
    before = w.storage.get_setting(f"account:{aid}", "overrides")
    r = put(c, aid, {"overrides": {"sync": {"reply_sub_comments": True}}})
    assert r.status_code == 400 and "还不能打开" in r.json()["error"], r.text
    assert w.storage.get_setting(f"account:{aid}", "overrides") == before
    assert "reply_sub_comments" not in c.get(f"/api/accounts/{aid}/settings").json()["overrides"].get("sync", {})
    r = put(c, aid, {"overrides": {"sync": {"reply_sub_comments": False}}})
    assert r.status_code == 200, r.text
    r = put(c, aid, {"reset": ["sync.reply_sub_comments"]})
    assert r.status_code == 200, r.text


def test_put_true_for_a_douyin_account_in_the_list_works(w):
    c = w.client("alice")
    aid = w.storage.upsert_account("douyin", "dy1", "抖音号", "", NOON, owner_id=w.alice)[0]
    w.manager.file_cfg.setdefault("platforms", {})[KEY] = [aid]
    r = put(c, aid, {"overrides": {"sync": {"reply_sub_comments": True}}})
    assert r.status_code == 200, r.text
    assert r.json()["effective"]["sync"]["reply_sub_comments"] is True
    assert w.storage.effective_config(w.manager.file_cfg, aid)["sync"]["reply_sub_comments"] is True


def test_put_true_for_a_xiaohongshu_account_works(w):
    c = w.client("alice")
    aid = w.storage.upsert_account("xiaohongshu", "xhs1", "小红书号", "", NOON, owner_id=w.alice)[0]
    r = put(c, aid, {"overrides": {"sync": {"reply_sub_comments": True}}})
    assert r.status_code == 200, r.text
    assert r.json()["effective"]["sync"]["reply_sub_comments"] is True
