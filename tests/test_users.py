"""平台使用者：邀请码注册、登录会话、锁定、管理员保护、初始管理员（SQLite，假时钟）。

每个测试跑两次：无前缀、表名前缀 sph_（autouse 的 table_prefix 让这个文件里所有 Storage.sqlite() 都带上它）。
"""
import hashlib
import json
import re
import sys
import threading

import pytest

from sph_reply import auth, schema
from sph_reply.db import DatabaseError
from sph_reply.store import Storage, StorageError
from sph_reply.users import AuthError, UserService

NOW = 1_800_000_000
DAY = 86400
INVITE_ERROR = "邀请码无效、已过期或已被使用"
BAD_LOGIN = "用户名或密码错误"
LOCKED = "密码错误次数过多，请 15 分钟后再试"
DISABLED = "这个账号已停用，请联系管理员"
LAST_ADMIN = "至少要保留一个管理员"
TOO_MANY = "尝试次数过多，请 15 分钟后再试"
BAD_NAME = "用户名只能用 3–32 位字母、数字、下划线、点或横线"


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


@pytest.fixture(autouse=True)
def cheap_scrypt(monkeypatch):
    """测试里把 scrypt 的成本调低（参数跟着哈希一起存，核对走的是同一条路），省下十几秒。"""
    monkeypatch.setattr(auth, "SCRYPT", {"n": 2 ** 8, "r": 8, "p": 1})


@pytest.fixture(autouse=True, params=["", "sph_"], ids=["no-prefix", "sph_"])
def table_prefix(request, monkeypatch):
    """这个文件里的 Storage.sqlite() 默认带上这个前缀（写死表名的 SQL 在 sph_ 那一轮会 no such table）。"""
    original = Storage.sqlite.__func__
    monkeypatch.setattr(Storage, "sqlite", classmethod(
        lambda cls, path=":memory:", table_prefix=request.param: original(cls, path, table_prefix)))
    return request.param


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def storage():
    st = Storage.sqlite()
    yield st
    st.close()


@pytest.fixture
def svc(storage, clock):
    return UserService(storage, clock=clock)


@pytest.fixture
def admin(svc):
    return svc.add_user("boss", "boss-pass-123", role="admin")


def invite(svc, admin, **kw):
    return svc.create_invite(admin["id"], **kw)["code"]


def fails(fn, message):
    with pytest.raises(AuthError) as info:
        fn()
    assert str(info.value) == message


def sha(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def dump(storage):
    """数据库里所有表的所有值（找明文用）。"""
    out = []
    for table in schema.TABLES:
        for row in storage.db.all(f"SELECT * FROM {storage.db.t(table)}"):
            out.extend(str(v) for v in row.values())
    return out


def sessions_of(storage, uid):
    return storage.db.scalar(f"SELECT COUNT(*) FROM {storage.db.t('user_sessions')} WHERE user_id = ?", (uid,))


def test_register_needs_a_valid_unused_invite(svc, storage, clock, admin):
    expired = invite(svc, admin, days=1)
    clock.advance(DAY)                                              # 正好到期也算过期
    revoked = invite(svc, admin)
    assert svc.revoke_invite(revoked) is True
    good = invite(svc, admin)

    for code in ("NOPE00000000", "", "   ", expired, revoked, expired.lower()):
        fails(lambda: svc.register(code, "alice", "alice-pass-1"), INVITE_ERROR)
    assert storage.count_users() == 1 and storage.find_user("alice") is None

    user = svc.register(f"  {good.lower()} ", "alice", "alice-pass-1", display_name="爱丽丝")  # 不分大小写、去空白
    assert (user["username"], user["display_name"], user["role"], user["status"]) == \
        ("alice", "爱丽丝", "member", "active")
    assert "password_hash" not in user
    fails(lambda: svc.register(good, "bob", "bob-pass-12"), INVITE_ERROR)   # 用过了


def test_invite_can_only_be_used_once(svc, storage, admin, tmp_path):
    code = invite(svc, admin)
    svc.register(code, "alice", "alice-pass-1")
    fails(lambda: svc.register(code, "bob", "bob-pass-12"), INVITE_ERROR)
    assert storage.find_user("bob") is None and storage.count_users() == 2

    # 两个程序（两条数据库连接）同时认领同一个码：单次码每个只有一个成功；限 2 次的码正好两个成功
    path = tmp_path / "race.db"
    conns = [Storage.sqlite(path) for _ in range(4)]
    try:
        codes = [(f"RACE{i:08d}", 1) for i in range(15)] + [(f"PAIR{i:08d}", 2) for i in range(5)]
        for c, uses in codes:
            conns[0].create_invite(c, "", 1, NOW, NOW + DAY, max_uses=uses)
        for c, uses in codes:
            barrier = threading.Barrier(len(conns))
            results, errors = [], []

            def claim(st, c=c, barrier=barrier, results=results, errors=errors):
                try:
                    barrier.wait()
                    results.append(st.claim_invite(c, NOW))
                except Exception as e:  # noqa: BLE001
                    errors.append(e)

            threads = [threading.Thread(target=claim, args=(st,)) for st in conns]
            [t.start() for t in threads]
            [t.join() for t in threads]
            assert errors == [] and results.count(True) == uses and len(results) == 4
            assert conns[1].get_invite(c)["use_count"] == uses
    finally:
        for st in conns:
            st.close()


def test_failed_user_creation_gives_the_invite_back(svc, storage, admin, monkeypatch):
    code = invite(svc, admin)
    fails(lambda: svc.register(code, "BOSS", "another-pass-1"), "用户名已存在")   # 先查到重名：邀请码不动
    assert storage.get_invite(code)["use_count"] == 0

    # 检查时用户名还没人用、建账号时才撞上（另一个人同时注册了同名）：邀请码要还回去
    monkeypatch.setattr(storage, "find_user", lambda name: None)
    fails(lambda: svc.register(code, "boss", "another-pass-1"), "用户名已存在")
    monkeypatch.undo()
    inv = storage.get_invite(code)
    assert (inv["use_count"], inv["used_by_names"]) == (0, [])

    # 建账号时数据库出错：同样还回去，错误照常拋出
    def broken(*args, **kwargs):
        raise DatabaseError("数据库操作失败：连接断了")

    monkeypatch.setattr(storage, "create_user", broken)
    with pytest.raises(DatabaseError):
        svc.register(code, "carol", "carol-pass-1")
    monkeypatch.undo()
    assert storage.get_invite(code)["use_count"] == 0

    svc.register(code, "carol", "carol-pass-1")
    inv = storage.get_invite(code)
    assert (inv["use_count"], inv["used_by_names"]) == (1, ["carol"])


def test_password_is_stored_as_hash_only(svc, storage, admin):
    pw = "Plain-Text-Pass-42"
    user = svc.register(invite(svc, admin), "alice", pw, display_name="爱丽丝")
    token, logged = svc.login("alice", pw)
    for shown in (user, logged, svc.user_for(token), *storage.list_users()):
        assert "password_hash" not in shown
        assert pw not in json.dumps(shown, ensure_ascii=False)
    assert not any(pw in v for v in dump(storage))                  # 任何表、任何栏都没有明文
    stored = json.loads(storage.find_user("alice")["password_hash"])
    assert auth.verify_password(pw, stored) and stored["algo"] == "scrypt"
    assert storage.get_user(user["id"])["password_hash"] == storage.find_user("alice")["password_hash"]
    assert {u["username"] for u in storage.list_users()} == {"boss", "alice"}


def test_username_is_case_insensitive_unique(svc, storage, admin):
    user = svc.register(invite(svc, admin), "Alice.W", "alice-pass-1")
    assert user["username"] == "alice.w"
    fails(lambda: svc.register(invite(svc, admin), "ALICE.w", "alice-pass-2"), "用户名已存在")
    fails(lambda: svc.add_user("alice.W", "alice-pass-3"), "用户名已存在")
    with pytest.raises(StorageError, match="用户名已存在"):
        storage.create_user("ALICE.W", "{}", "", "member", NOW)
    assert storage.find_user("ALICE.W")["id"] == user["id"]
    assert svc.login("aLiCe.W", "alice-pass-1")[1]["id"] == user["id"]
    assert storage.count_users() == 2

    code = invite(svc, admin)
    for bad in ("ab", "a" * 33, "has space", "名字abc", "semi;colon", "ab\nc", " ab ", None):
        fails(lambda: svc.register(code, bad, "good-pass-1"), BAD_NAME)
    fails(lambda: svc.register(code, "dave", "short"), "密码至少 8 位")
    fails(lambda: svc.register(code, "dave1234", "DAVE1234"), "密码不能和用户名相同")
    with pytest.raises(AuthError):
        svc.register(code, "dave", "x" * 129)
    assert storage.get_invite(code)["use_count"] == 0               # 格式不对时邀请码不消耗
    assert svc.register(code, "a-b_c.9", "x" * 128)["username"] == "a-b_c.9"


def test_login_lockout_after_five_failures(svc, storage, admin, clock):
    for _ in range(5):
        fails(lambda: svc.login("boss", "wrong-pass"), BAD_LOGIN)
    fails(lambda: svc.login("boss", "boss-pass-123"), LOCKED)       # 第 6 次：密码对也不行
    fails(lambda: svc.login("BOSS", "boss-pass-123"), LOCKED)       # 换大小写也一样
    clock.advance(15 * 60 - 1)
    fails(lambda: svc.login("boss", "boss-pass-123"), LOCKED)
    clock.advance(1)
    token, user = svc.login("boss", "boss-pass-123")
    assert user["username"] == "boss" and user["last_login_at"] == clock.t
    assert storage.get_user(user["id"])["last_login_at"] == clock.t

    # 成功一次就清零
    for _ in range(4):
        fails(lambda: svc.login("boss", "wrong-pass"), BAD_LOGIN)
    svc.login("boss", "boss-pass-123")
    for _ in range(4):
        fails(lambda: svc.login("boss", "wrong-pass"), BAD_LOGIN)
    svc.login("boss", "boss-pass-123")

    # 15 分钟以前的失败不算
    for _ in range(4):
        fails(lambda: svc.login("boss", "wrong-pass"), BAD_LOGIN)
    clock.advance(15 * 60)
    fails(lambda: svc.login("boss", "wrong-pass"), BAD_LOGIN)
    svc.login("boss", "boss-pass-123")

    fails(lambda: svc.login("nobody", "whatever-1"), BAD_LOGIN)     # 用户名不存在：同一句话
    fails(lambda: svc.login("", ""), BAD_LOGIN)


def test_session_token_is_stored_hashed_and_expires(svc, storage, admin, clock):
    token, _ = svc.login("boss", "boss-pass-123")
    assert len(token) >= 40
    assert not any(token in v for v in dump(storage))               # 数据库里找不到 token 原文
    rows = storage.db.all(f"SELECT * FROM {storage.db.t('user_sessions')}")
    assert [(r["token_hash"], r["user_id"], r["expires_at"]) for r in rows] == \
        [(sha(token), admin["id"], NOW + 14 * DAY)]
    assert svc.user_for(token)["id"] == admin["id"]
    for bogus in ("not-a-token", "", None, sha(token)):
        assert svc.user_for(bogus) is None

    clock.advance(DAY)                                              # 还剩一大半：不延长
    assert svc.user_for(token) is not None
    assert storage.get_session(sha(token))["expires_at"] == NOW + 14 * DAY
    clock.advance(7 * DAY)                                          # 剩不到一半：延长
    assert svc.user_for(token) is not None
    assert storage.get_session(sha(token))["expires_at"] == clock.t + 14 * DAY
    clock.advance(14 * DAY)                                         # 到期
    assert svc.user_for(token) is None
    assert storage.get_session(sha(token)) is None                  # 过期的会话顺手删掉

    other, _ = svc.login("boss", "boss-pass-123")
    svc.logout(other)
    assert svc.user_for(other) is None and storage.get_session(sha(other)) is None

    short = UserService(storage, clock=clock, session_days=1)
    t, _ = short.login("boss", "boss-pass-123")
    assert storage.get_session(sha(t))["expires_at"] == clock.t + DAY
    storage.add_session("f" * 64, admin["id"], clock.t, clock.t + 5)
    assert storage.purge_sessions(clock.t + 5) == 1 and storage.get_session("f" * 64) is None


def test_disabled_user_cannot_log_in_and_sessions_end(svc, storage, admin):
    alice = svc.add_user("alice", "alice-pass-1")
    t1, _ = svc.login("alice", "alice-pass-1")
    t2, _ = svc.login("alice", "alice-pass-1")
    svc.set_status(alice["id"], "disabled", admin["id"])
    assert svc.user_for(t1) is None and svc.user_for(t2) is None
    assert sessions_of(storage, alice["id"]) == 0
    fails(lambda: svc.login("alice", "alice-pass-1"), DISABLED)
    fails(lambda: svc.login("alice", "wrong-pass-1"), BAD_LOGIN)    # 密码不对时不透露账号状态

    # 会话还留在库里（例如别的程序直接改了状态）：停用后照样不能用，并顺手删掉
    storage.update_user(alice["id"], status="active")
    t3, _ = svc.login("alice", "alice-pass-1")
    storage.update_user(alice["id"], status="disabled")
    assert svc.user_for(t3) is None and storage.get_session(sha(t3)) is None

    svc.set_status(alice["id"], "active", admin["id"])
    assert svc.login("alice", "alice-pass-1")[1]["status"] == "active"
    with pytest.raises(AuthError):
        svc.set_status(alice["id"], "deleted", admin["id"])
    with pytest.raises(AuthError):
        svc.set_status(987654, "disabled", admin["id"])


def test_change_password_ends_other_sessions(svc, storage, admin, clock):
    alice = svc.add_user("alice", "alice-pass-1")
    t1, _ = svc.login("alice", "alice-pass-1")
    t2, _ = svc.login("alice", "alice-pass-1")
    fails(lambda: svc.change_password(alice["id"], "wrong-old-1", "alice-new-pass"), "原密码不正确")
    fails(lambda: svc.change_password(alice["id"], "alice-pass-1", "short"), "密码至少 8 位")
    assert svc.user_for(t1) and svc.user_for(t2)                    # 没改成：会话都还在

    clock.advance(60)
    svc.change_password(alice["id"], "alice-pass-1", "alice-new-pass", keep_token=t1)
    assert svc.user_for(t1)["id"] == alice["id"] and svc.user_for(t2) is None
    assert storage.get_user(alice["id"])["password_changed_at"] == NOW + 60
    fails(lambda: svc.login("alice", "alice-pass-1"), BAD_LOGIN)
    t3, _ = svc.login("alice", "alice-new-pass")

    svc.change_password(alice["id"], "alice-new-pass", "alice-pass-3")   # 不留会话：全部失效
    assert svc.user_for(t1) is None and svc.user_for(t3) is None

    # 管理员重置：临时密码 12 位，这个人所有会话都失效
    t4, _ = svc.login("alice", "alice-pass-3")
    temp = svc.reset_password(alice["id"])
    assert len(temp) == 12 and temp.isalnum()
    assert svc.user_for(t4) is None and sessions_of(storage, alice["id"]) == 0
    assert not any(temp in v for v in dump(storage))
    assert svc.login("alice", temp)[1]["id"] == alice["id"]
    fails(lambda: svc.login("alice", "alice-pass-3"), BAD_LOGIN)


def test_last_admin_cannot_be_demoted_or_disabled(svc, storage, admin):
    member = svc.add_user("alice", "alice-pass-1")
    fails(lambda: svc.set_role(admin["id"], "member", member["id"]), LAST_ADMIN)
    fails(lambda: svc.set_status(admin["id"], "disabled", member["id"]), LAST_ADMIN)
    fails(lambda: svc.set_role(admin["id"], "member", admin["id"]), "不能修改自己的角色")
    fails(lambda: svc.set_status(admin["id"], "disabled", admin["id"]), "不能修改自己的状态")
    boss = storage.get_user(admin["id"])
    assert (boss["role"], boss["status"]) == ("admin", "active")

    second = svc.add_user("boss2", "boss2-pass-1", role="admin")
    assert svc.set_role(second["id"], "member", admin["id"])["role"] == "member"   # 还剩一个：可以
    fails(lambda: svc.set_role(admin["id"], "member", second["id"]), LAST_ADMIN)

    svc.set_role(member["id"], "admin", admin["id"])
    svc.set_status(member["id"], "disabled", admin["id"])           # 停用的管理员不算数
    fails(lambda: svc.set_role(admin["id"], "member", second["id"]), LAST_ADMIN)
    fails(lambda: svc.set_status(admin["id"], "disabled", second["id"]), LAST_ADMIN)

    svc.set_status(member["id"], "active", admin["id"])
    svc.set_role(admin["id"], "member", member["id"])               # 另有一个在用的管理员：可以
    assert storage.count_users(role="admin", status="active") == 1
    assert storage.count_users(role="admin") == 1 and storage.count_users(status="active") == 3
    fails(lambda: svc.set_role(second["id"], "owner", member["id"]), "角色不对")


def test_invites_have_readable_codes_and_a_bounded_lifetime(svc, storage, admin, clock):
    inv = svc.create_invite(admin["id"], note="给小王", days=3)
    assert re.fullmatch(r"[A-HJ-NP-Z2-9]{12}", inv["code"])        # 大写英数，没有 0/O/1/I
    assert set(inv) == {"code", "note", "created_by", "created_at", "expires_at", "max_uses", "use_count",
                        "revoked", "used_by_names"}
    assert (inv["note"], inv["created_by"], inv["created_at"], inv["expires_at"], inv["max_uses"],
            inv["use_count"], inv["revoked"], inv["used_by_names"]) == \
        ("给小王", admin["id"], NOW, NOW + 3 * DAY, 1, 0, 0, [])     # 默认：用一次
    assert svc.create_invite(admin["id"])["expires_at"] == NOW + 7 * DAY
    for bad in (0, 3651, "x", True, 1.5):
        fails(lambda: svc.create_invite(admin["id"], days=bad), "有效天数要在 1 到 3650 之间")
    assert svc.create_invite(admin["id"], days=30)["expires_at"] == NOW + 30 * DAY
    assert svc.create_invite(admin["id"], days=3650)["expires_at"] == NOW + 3650 * DAY
    for bad in (0, -1, "x", True):
        with pytest.raises(AuthError):
            svc.create_invite(admin["id"], max_uses=bad)
    assert len({svc.create_invite(admin["id"])["code"] for _ in range(20)}) == 20

    svc.register(inv["code"], "alice", "alice-pass-1")
    listed = {i["code"]: i for i in svc.list_invites()}
    assert (listed[inv["code"]]["use_count"], listed[inv["code"]]["used_by_names"]) == (1, ["alice"])

    other = svc.create_invite(admin["id"])["code"]
    assert svc.revoke_invite(other) is True
    assert {i["code"]: i for i in svc.list_invites()}[other]["revoked"] == 1
    assert svc.revoke_invite(inv["code"]) is False                  # 用完了的码作废不了
    assert svc.revoke_invite("NOSUCHCODE22") is False

    # 注册到一半程序挂了（已计一次、却没有记到是谁用的）的码：可以作废
    stuck = svc.create_invite(admin["id"])["code"]
    assert storage.claim_invite(stuck, NOW) is True
    assert svc.revoke_invite(stuck) is True and storage.get_invite(stuck)["revoked"] == 1


# ---- 不能借注册查用户名，也不能从别处把管理员锁死 ----

def test_unknown_invite_does_not_reveal_whether_a_username_exists(svc, storage, admin):
    for name in ("boss", "BOSS", "nobody"):                         # 已有的、没有的用户名：同一句话
        fails(lambda: svc.register("NOPE00000000", name, "another-pass-1"), INVITE_ERROR)
    used = invite(svc, admin)
    svc.register(used, "alice", "alice-pass-1")
    fails(lambda: svc.register(used, "boss", "another-pass-1"), INVITE_ERROR)

    # 先查邀请码，但不消耗它：有效码＋已有的用户名 →「用户名已存在」，码还能用
    good = invite(svc, admin)
    fails(lambda: svc.register(good, "boss", "another-pass-1"), "用户名已存在")
    assert storage.get_invite(good)["use_count"] == 0
    assert svc.register(good, "carol", "carol-pass-1")["username"] == "carol"


def test_bad_invites_are_limited_per_ip(svc, storage, admin, clock):
    good = invite(svc, admin)
    for i in range(10):
        fails(lambda: svc.register(f"BAD{i:09d}", "alice", "alice-pass-1", ip="1.2.3.4"), INVITE_ERROR)
    fails(lambda: svc.register(good, "alice", "alice-pass-1", ip="1.2.3.4"), TOO_MANY)   # 有效码也先挡下
    assert storage.get_invite(good)["use_count"] == 0
    assert svc.register(good, "alice", "alice-pass-1", ip="5.6.7.8")["username"] == "alice"   # 别的地址不受影响
    later = invite(svc, admin)
    clock.advance(15 * 60)
    assert svc.register(later, "bob", "bob-pass-123", ip="1.2.3.4")["username"] == "bob"


def test_lockout_is_per_username_and_ip(svc, storage, admin, clock):
    alice = svc.add_user("alice", "alice-pass-1")
    for _ in range(5):
        fails(lambda: svc.login("boss", "wrong-pass", ip="1.1.1.1"), BAD_LOGIN)
    fails(lambda: svc.login("boss", "boss-pass-123", ip="1.1.1.1"), LOCKED)
    assert svc.login("boss", "boss-pass-123", ip="2.2.2.2")[1]["id"] == admin["id"]   # 别人锁不住管理员
    assert svc.login("boss", "boss-pass-123")[1]["id"] == admin["id"]                 # ip="" 是另一个键
    assert svc.login("alice", "alice-pass-1", ip="1.1.1.1")[1]["id"] == alice["id"]   # 同地址的别的用户名照常

    # 成功登录只清掉自己这个（用户名, 地址）的计数
    clock.advance(15 * 60)
    for _ in range(4):
        fails(lambda: svc.login("boss", "wrong-pass", ip="1.1.1.1"), BAD_LOGIN)
    svc.login("boss", "boss-pass-123", ip="2.2.2.2")
    fails(lambda: svc.login("boss", "wrong-pass", ip="1.1.1.1"), BAD_LOGIN)
    fails(lambda: svc.login("boss", "boss-pass-123", ip="1.1.1.1"), LOCKED)
    clock.advance(15 * 60)
    svc.login("boss", "boss-pass-123", ip="1.1.1.1")


def test_one_ip_is_limited_across_usernames(svc, storage, admin, clock):
    for i in range(19):
        fails(lambda: svc.login(f"guess{i:02d}", "wrong-pass", ip="3.3.3.3"), BAD_LOGIN)
    svc.login("boss", "boss-pass-123", ip="3.3.3.3")                # 还没到 20 次
    fails(lambda: svc.login("guess99", "wrong-pass", ip="3.3.3.3"), BAD_LOGIN)
    fails(lambda: svc.login("boss", "boss-pass-123", ip="3.3.3.3"), LOCKED)   # 整个地址锁住
    assert svc.login("boss", "boss-pass-123", ip="4.4.4.4")[1]["id"] == admin["id"]
    clock.advance(15 * 60)
    svc.login("boss", "boss-pass-123", ip="3.3.3.3")


def test_reset_password_clears_lockout(svc, storage, admin):
    alice = svc.add_user("alice", "alice-pass-1")
    for ip in ("1.1.1.1", "2.2.2.2"):
        for _ in range(5):
            fails(lambda: svc.login("alice", "wrong-pass", ip=ip), BAD_LOGIN)
        fails(lambda: svc.login("alice", "alice-pass-1", ip=ip), LOCKED)
    temp = svc.reset_password(alice["id"])
    for ip in ("1.1.1.1", "2.2.2.2"):
        assert svc.login("alice", temp, ip=ip)[1]["id"] == alice["id"]


def test_change_password_wrong_old_counts_as_failure(svc, storage, admin):
    alice = svc.add_user("alice", "alice-pass-1")
    token, _ = svc.login("alice", "alice-pass-1", ip="1.1.1.1")
    for _ in range(3):
        fails(lambda: svc.change_password(alice["id"], "wrong-old-1", "alice-new-pass", ip="1.1.1.1"), "原密码不正确")
    for _ in range(2):
        fails(lambda: svc.login("alice", "wrong-pass", ip="1.1.1.1"), BAD_LOGIN)   # 和登录失败算在一起
    fails(lambda: svc.change_password(alice["id"], "alice-pass-1", "alice-new-pass", ip="1.1.1.1"), LOCKED)
    fails(lambda: svc.login("alice", "alice-pass-1", ip="1.1.1.1"), LOCKED)
    assert svc.user_for(token)["id"] == alice["id"]                 # 没改成
    svc.change_password(alice["id"], "alice-pass-1", "alice-new-pass", keep_token=token, ip="2.2.2.2")
    assert svc.login("alice", "alice-new-pass", ip="2.2.2.2")[1]["id"] == alice["id"]


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI 只在 Windows 上可用")
def test_bootstrap_admin_created_only_when_no_users(tmp_path, clock):
    def protect(path, payload):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        path.write_bytes(auth.dpapi_protect(raw))
        return path

    path = tmp_path / "admin.dpapi"
    st = Storage.sqlite()
    svc = UserService(st, clock=clock)
    assert svc.ensure_bootstrap_admin(path) is False                # 没有文件：不建、不报错
    assert st.count_users() == 0

    protect(path, {"username": "Boss", "password_hash": auth.hash_password("boss-pass-123")})
    assert svc.ensure_bootstrap_admin(path) is True
    boss = st.find_user("boss")
    assert (boss["role"], boss["status"]) == ("admin", "active")
    assert svc.login("boss", "boss-pass-123")[1]["role"] == "admin"
    assert svc.ensure_bootstrap_admin(path) is False                # 已经有使用者：不再建
    assert st.count_users() == 1

    other = UserService(Storage.sqlite(), clock=clock)
    other.add_user("alice", "alice-pass-1")
    assert other.ensure_bootstrap_admin(str(path)) is False
    assert other.storage.find_user("boss") is None

    # password_hash 也可以是 JSON 字符串
    as_text = protect(tmp_path / "text.dpapi",
                      {"username": "root1", "password_hash": json.dumps(auth.hash_password("root-pass-1"))})
    third = UserService(Storage.sqlite(), clock=clock)
    assert third.ensure_bootstrap_admin(as_text) is True
    assert third.login("root1", "root-pass-1")[1]["role"] == "admin"

    # 文件坏了：不建、不报错，记一笔不含内容的警告
    broken = {
        "not-dpapi.dpapi": None,
        "not-json.dpapi": b"secret-but-not-json",
        "missing-field.dpapi": {"username": "root2"},
        "bad-name.dpapi": {"username": "has space", "password_hash": auth.hash_password("root-pass-2")},
    }
    for name, payload in broken.items():
        p = tmp_path / name
        if payload is None:
            p.write_bytes(b"secret-but-not-dpapi")
        else:
            protect(p, payload)
        fresh = UserService(Storage.sqlite(), clock=clock)
        assert fresh.ensure_bootstrap_admin(p) is False, name
        assert fresh.storage.count_users() == 0
        warns = [e["message"] for e in fresh.storage.events() if e["level"] == "warn"]
        assert len(warns) == 1, name
        assert "secret" not in warns[0] and "root2" not in warns[0] and "hash" not in warns[0]


# ---- 老板指定的固定邀请码，大家共用 ----

def test_shared_invite_can_be_used_by_many_people(svc, storage, admin, clock):
    code = svc.create_invite(admin["id"], code="Team-1234", days=None, max_uses=None)["code"]
    for name in ("alice", "bob", "carol"):
        assert svc.register(code, name, f"{name}-pass-1")["role"] == "member"
        clock.advance(60)
    inv = storage.get_invite(code)
    assert (inv["max_uses"], inv["use_count"], inv["expires_at"]) == (None, 3, None)
    assert inv["used_by_names"] == ["alice", "bob", "carol"]
    assert {i["code"]: i for i in svc.list_invites()}[code]["used_by_names"] == ["alice", "bob", "carol"]
    assert svc.revoke_invite(code) is True                          # 共用码随时可以作废
    fails(lambda: svc.register(code, "dave", "dave-pass-12"), INVITE_ERROR)


def test_limited_invite_stops_at_max_uses(svc, storage, admin):
    code = invite(svc, admin, max_uses=2)
    svc.register(code, "alice", "alice-pass-1")
    svc.register(code, "bob", "bob-pass-123")
    fails(lambda: svc.register(code, "carol", "carol-pass-1"), INVITE_ERROR)
    assert storage.find_user("carol") is None
    assert (storage.get_invite(code)["use_count"], storage.claim_invite(code, NOW)) == (2, False)
    assert svc.revoke_invite(code) is False                         # 已经用满


def test_invite_with_no_expiry_never_expires(svc, storage, admin, clock):
    inv = svc.create_invite(admin["id"], days=None)
    assert (inv["expires_at"], inv["max_uses"]) == (None, 1)
    clock.advance(20 * 365 * DAY)
    assert svc.register(inv["code"], "alice", "alice-pass-1")["username"] == "alice"

    dated = invite(svc, admin, days=1, max_uses=None)               # 不限次数，但会过期
    svc.register(dated, "bob", "bob-pass-123")
    clock.advance(DAY)
    fails(lambda: svc.register(dated, "carol", "carol-pass-1"), INVITE_ERROR)


def test_custom_invite_code_is_case_insensitive(svc, storage, admin):
    inv = svc.create_invite(admin["id"], code=" Team-1234 ", max_uses=None)
    assert inv["code"] == "TEAM-1234" and storage.get_invite("TEAM-1234") is not None
    assert svc.register("team-1234", "alice", "alice-pass-1")["username"] == "alice"
    assert svc.register("TEAM-1234", "bob", "bob-pass-123")["username"] == "bob"
    for taken in ("team-1234", "TEAM-1234"):
        fails(lambda: svc.create_invite(admin["id"], code=taken), "这个邀请码已存在")
    for bad in ("abc", "a" * 33, "有中文的码", "has space", "a.b.c.d", "a+bcd", ""):
        fails(lambda: svc.create_invite(admin["id"], code=bad), "邀请码只能用 4–32 位字母、数字、下划线或横线")
    assert svc.create_invite(admin["id"], code="team_A-01")["code"] == "TEAM_A-01"
    assert svc.revoke_invite("team-1234") is True


def test_failed_registration_does_not_consume_a_shared_invite(svc, storage, admin, monkeypatch):
    code = svc.create_invite(admin["id"], code="SHARED-2", max_uses=2)["code"]

    def broken(*args, **kwargs):
        raise DatabaseError("数据库操作失败：连接断了")

    with monkeypatch.context() as m:
        m.setattr(storage, "create_user", broken)
        with pytest.raises(DatabaseError):
            svc.register(code, "alice", "alice-pass-1")
    assert storage.get_invite(code)["use_count"] == 0
    with monkeypatch.context() as m:                                # 同时有人注册了同名
        m.setattr(storage, "find_user", lambda name: None)
        fails(lambda: svc.register(code, "boss", "another-pass-1"), "用户名已存在")
    assert storage.get_invite(code)["use_count"] == 0

    svc.register(code, "alice", "alice-pass-1")
    svc.register(code, "bob", "bob-pass-123")                       # 两次失败都没占名额
    inv = storage.get_invite(code)
    assert (inv["use_count"], inv["used_by_names"]) == (2, ["alice", "bob"])
    fails(lambda: svc.register(code, "carol", "carol-pass-1"), INVITE_ERROR)


def _protect(path, payload):
    path.write_bytes(auth.dpapi_protect(json.dumps(payload).encode("utf-8")))
    return path


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI 只在 Windows 上可用")
def test_bootstrap_creates_the_invite_once(tmp_path, clock):
    path = _protect(tmp_path / "admin.dpapi", {
        "username": "Boss", "password_hash": auth.hash_password("boss-pass-123"),
        "invite": {"code": "Team-1234", "max_uses": None, "days": None}})
    st = Storage.sqlite(tmp_path / "sph.db")
    svc = UserService(st, clock=clock)
    assert svc.ensure_bootstrap_admin(path) is True
    boss = st.find_user("boss")
    inv = st.get_invite("TEAM-1234")
    assert (inv["created_by"], inv["max_uses"], inv["expires_at"], inv["revoked"]) == (boss["id"], None, None, 0)
    assert svc.register("team-1234", "alice", "alice-pass-1")["username"] == "alice"

    # 管理员作废了它：重启（再跑一次）不会重建，也不会复活
    assert svc.revoke_invite("TEAM-1234") is True
    st.close()
    st = Storage.sqlite(tmp_path / "sph.db")
    svc = UserService(st, clock=clock)
    assert svc.ensure_bootstrap_admin(path) is False
    assert st.get_invite("TEAM-1234")["revoked"] == 1
    st.db.execute(f"DELETE FROM {st.db.t('invites')} WHERE code = ?", ("TEAM-1234",))    # 整个删掉也一样
    assert svc.ensure_bootstrap_admin(path) is False
    assert st.get_invite("TEAM-1234") is None
    st.close()

    # 管理员早就有了（上一版部署建的），邀请码还没建过：照样补建，归这个管理员
    old = UserService(Storage.sqlite(), clock=clock)
    boss2 = old.add_user("boss", "boss-pass-123", role="admin")
    old.add_user("alice", "alice-pass-1")
    assert old.ensure_bootstrap_admin(path) is False
    inv = old.storage.get_invite("TEAM-1234")
    assert (inv["created_by"], inv["max_uses"]) == (boss2["id"], None)

    # 已经有同名的码（管理员自己建的）：不动它
    mine = UserService(Storage.sqlite(), clock=clock)
    me = mine.add_user("boss", "boss-pass-123", role="admin")
    mine.create_invite(me["id"], note="我自己建的", code="TEAM-1234", max_uses=5)
    mine.ensure_bootstrap_admin(path)
    assert (mine.storage.get_invite("TEAM-1234")["note"], mine.storage.get_invite("TEAM-1234")["max_uses"]) == \
        ("我自己建的", 5)

    # 邀请码设置不对：管理员照建，邀请码跳过，记一笔警告（不含内容）
    bad = _protect(tmp_path / "bad-invite.dpapi", {
        "username": "root1", "password_hash": auth.hash_password("root-pass-1"),
        "invite": {"code": "Q!Z", "max_uses": 0, "days": None}})
    fresh = UserService(Storage.sqlite(), clock=clock)
    assert fresh.ensure_bootstrap_admin(bad) is True
    assert fresh.storage.list_invites() == []
    warns = [e["message"] for e in fresh.storage.events() if e["level"] == "warn"]
    assert len(warns) == 1 and "Q!Z" not in warns[0]
