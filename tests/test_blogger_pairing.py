"""小助手配对、令牌、移除。假时钟，不连网。"""
import pytest

from sph_reply import auth, config
from sph_reply.blogger_service import ALPHABET, BloggerService
from sph_reply.blogger_store import BloggerStore
from sph_reply.service import ActionError
from sph_reply.store import Storage
from sph_reply.users import UserService, token_hash

NOW = 1_800_000_000


@pytest.fixture(autouse=True)
def cheap_scrypt(monkeypatch):
    monkeypatch.setattr(auth, "SCRYPT", {"n": 2 ** 8, "r": 8, "p": 1})


class Env:
    def __init__(self):
        self.now = NOW
        self.st = Storage.sqlite()
        self.users = UserService(self.st, clock=lambda: self.now)
        self.boss = self.users.add_user("boss", "boss-pass-123", role="admin")
        self.alice = self.users.add_user("alice", "alice-pass-1")
        self.store = BloggerStore(self.st.db)
        self.svc = BloggerService(self.store, dict(config.DEFAULTS["blogger"]), completer=lambda: None,
                                  clock=lambda: self.now)

    def pair(self, name="办公室"):
        started = self.svc.start_pairing(self.alice["id"], name)
        return started, self.svc.pair(started["code"], "PC-1", "0.1.0")


@pytest.fixture
def env():
    e = Env()
    yield e
    e.st.close()


def test_pair_flow(env):
    started = env.svc.start_pairing(env.alice["id"], "办公室")
    assert len(started["code"]) == 8 and set(started["code"]) <= set(ALPHABET)
    assert started["expires_at"] == NOW + 600
    row = env.store.get_helper(started["helper_id"])
    assert row["status"] == "pending" and row["pair_code_hash"] == token_hash(started["code"])
    assert started["code"] not in str(row)                                  # 库里只有哈希
    paired = env.svc.pair(started["code"].lower(), "PC-1", "0.1.0")        # 大小写不敏感
    assert paired["helper_id"] == started["helper_id"] and paired["token"].startswith("sphh_")
    helper = env.svc.helper_for_token(paired["token"])
    assert helper["id"] == started["helper_id"] and helper["status"] == "active"
    assert helper["owner_id"] == env.alice["id"] and helper["version"] == "0.1.0"
    row = env.store.get_helper(started["helper_id"])
    assert row["token_hash"] == token_hash(paired["token"]) and paired["token"] not in str(row)
    assert row["pair_code_hash"] is None
    assert env.svc.helper_for_token(None) is None and env.svc.helper_for_token("") is None
    assert env.svc.helper_for_token("sphh_wrong") is None


def test_pair_code_single_use_and_expiry(env):
    started = env.svc.start_pairing(env.alice["id"], "甲")
    env.svc.pair(started["code"], "PC", "1")
    with pytest.raises(ActionError, match="配对码不对或已过期"):
        env.svc.pair(started["code"], "PC", "1")
    second = env.svc.start_pairing(env.alice["id"], "乙")
    env.now = NOW + 601
    with pytest.raises(ActionError, match="配对码不对或已过期"):
        env.svc.pair(second["code"], "PC", "1")
    with pytest.raises(ActionError, match="配对码不对或已过期"):
        env.svc.pair("", "PC", "1")
    with pytest.raises(ActionError, match="配对码不对或已过期"):
        env.svc.pair("ZZZZZZZZ", "PC", "1")
    third = env.svc.start_pairing(env.alice["id"], "丙")          # 刚好 600 秒内还能用
    env.now += 600
    assert env.svc.pair(third["code"], "PC", "1")["token"]


def test_token_dies_with_user_or_revoke(env):
    _started, paired = env.pair()
    assert env.svc.helper_for_token(paired["token"])
    env.svc.revoke(paired["helper_id"])
    assert env.svc.helper_for_token(paired["token"]) is None
    row = env.store.get_helper(paired["helper_id"])
    assert row["status"] == "revoked" and row["token_hash"] is None

    _started, paired = env.pair("第二台")
    assert env.svc.helper_for_token(paired["token"])
    env.users.set_status(env.alice["id"], "disabled", env.boss["id"])
    assert env.svc.helper_for_token(paired["token"]) is None
    env.users.set_status(env.alice["id"], "active", env.boss["id"])
    assert env.svc.helper_for_token(paired["token"])                        # 恢复启用后又能用
    env.st.db.execute("UPDATE " + env.st.db.t("helpers") + " SET status = 'pending' WHERE id = ?",
                      (paired["helper_id"],))
    assert env.svc.helper_for_token(paired["token"]) is None                # 不是 active
    env.st.db.execute("UPDATE " + env.st.db.t("helpers") + " SET status = 'active' WHERE id = ?",
                      (paired["helper_id"],))
    env.users.delete_user(env.alice["id"], env.boss["id"])
    assert env.svc.helper_for_token(paired["token"]) is None


def test_max_three_helpers(env):
    for i in range(3):
        env.svc.start_pairing(env.alice["id"], f"电脑{i}")
    with pytest.raises(ActionError, match="最多只能添加 3 台电脑"):
        env.svc.start_pairing(env.alice["id"], "第四台")
    # 别人不受影响；移除一台后又能加
    assert env.svc.start_pairing(env.boss["id"], "老板的")["code"]
    first = env.store.list_helpers(env.alice["id"])[0]["id"]
    env.svc.revoke(first)
    assert env.svc.start_pairing(env.alice["id"], "第四台")["code"]
    # 配对码过期没用的不占名额
    env.now += 700
    assert env.svc.start_pairing(env.alice["id"], "又一台")["code"]
    assert len(env.store.list_helpers(env.alice["id"])) <= 3


def test_revoke_returns_approved_to_drafted(env):
    _started, paired = env.pair()
    hid = paired["helper_id"]
    other = env.svc.start_pairing(env.alice["id"], "另一台")["helper_id"]
    uid = env.alice["id"]
    bid = env.store.add_blogger(uid, hid, "v2_x@finder", "博主", NOW)
    ids = {}
    for n, (status, helper) in enumerate([("approved", hid), ("approved", hid), ("sending", hid),
                                           ("sent", hid), ("approved", other)]):
        vid = env.store.add_video(bid, f"o{n}", NOW)
        ids[n] = env.store.add_comment(uid, bid, vid, helper, f"评论{n}", status, NOW)
    env.svc.revoke(hid)
    rows = {r["id"]: r for r in env.st.db.all("SELECT * FROM " + env.st.db.t("blog_comments"))}
    assert [rows[ids[0]]["status"], rows[ids[1]]["status"]] == ["drafted", "drafted"]
    assert rows[ids[0]]["reason"] == "电脑已移除"
    assert rows[ids[2]]["status"] == "sending" and rows[ids[3]]["status"] == "sent"
    assert rows[ids[4]]["status"] == "approved"                              # 别的小助手不动
    env.svc.revoke(hid)                                                       # 重复移除不出错


def test_pairing_keeps_the_name_the_user_gave_and_fills_an_empty_one(env):
    named, _ = env.pair("办公室电脑")
    assert env.store.get_helper(named["helper_id"])["name"] == "办公室电脑"        # 不被小助手的设备名覆盖
    started = env.svc.start_pairing(env.alice["id"], "")
    env.svc.pair(started["code"], "PC-2", "0.1.0")
    assert env.store.get_helper(started["helper_id"])["name"] == "PC-2"             # 没起名才用设备名
