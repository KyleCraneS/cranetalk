"""平台使用者：凭邀请码注册、用户名密码登录、登录会话、管理员管理使用者和邀请码。

- 密码只存 auth.hash_password 的 scrypt 哈希（JSON 放在 users.password_hash）；回给调用方的使用者资料
  一律不含哈希。reset_password 返回的临时密码是唯一会出现明文密码的地方（给管理员转交本人）。
- 登录会话：token＝secrets.token_urlsafe(32) 只交给浏览器；数据库只存 sha256(token)。
- 防猜（计数放在内存里，做法同 auth.Gate，15 分钟窗口、锁 15 分钟）：
  同一（用户名, 地址）错 5 次锁这一对——别处的人锁不住管理员；同一地址不分用户名错 20 次锁整个地址；
  同一地址填错邀请码 10 次锁这个地址的注册；同一地址一小时最多注册成功 20 个（共用邀请码外流或被猜到时，
  挡住批量注册和随之而来的 AI 费用）。ip="" （命令行、测试）也算一个地址。
- 注册时先查邀请码（不消耗）再查用户名：没有有效邀请码的人问不出某个用户名存不存在。
- 邀请码可以自订（例如老板指定、大家共用的码）、可以多次使用、可以永不过期；每用一次 use_count 加 1
  （条件 UPDATE，不会超过 max_uses），用的人记在 invite_uses；注册失败会把这一次还回去。
- AuthError 的讯息是简体中文，可以直接显示在界面上。
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable, Hashable

from .auth import FAIL_WINDOW, LOCK_SECONDS, MAX_FAILS, dpapi_unprotect, hash_password, verify_password
from .db import DatabaseError
from .limiter import Quota
from .store import USER_ROLES, USER_STATUSES, Storage, StorageError

USERNAME_RE = re.compile(r"[A-Za-z0-9_.-]{3,32}")
MIN_PASSWORD, MAX_PASSWORD = 8, 128
MAX_LOGIN_PASSWORD = 1024           # 登录时比这还长的直接当错，不拿去算哈希
MAX_DISPLAY_NAME = 64
MAX_NOTE = 191
INVITE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"        # 系统产生的码：大写英数，去掉 0/O/1/I
INVITE_LENGTH = 12
INVITE_CODE_RE = re.compile(r"[A-Za-z0-9_-]{4,32}")         # 自订的码（存成大写）
MAX_INVITE_DAYS = 3650
MAX_INVITE_USES = 1_000_000
BOOTSTRAP_INVITE_SCOPE, BOOTSTRAP_INVITE_DONE = "global", "bootstrap_invite_done"
TEMP_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"   # 临时密码，去掉易混的字
TEMP_LENGTH = 12
AUTH_CACHE_SECONDS = 5               # 同一个会话 token 的鉴权结果缓存这么久
AUTH_CACHE_MAX = 1000               # 缓存最多这么多条，超过就清最旧的
MAX_TRACKED = 5000                  # 每种失败计数最多记这么多个键，超过就清掉过期的
MAX_IP_FAILS = 20                   # 同一地址（不分用户名）的登录失败上限
MAX_INVITE_FAILS = 10               # 同一地址填错邀请码的上限
MAX_SIGNUPS_PER_IP = 20             # 同一地址一小时内最多注册成功这么多个（团队同一出口 IP 的成员一起注册）
SIGNUP_WINDOW = 3600

BAD_NAME = "用户名只能用 3–32 位字母、数字、下划线、点或横线"
SHORT_PASSWORD = f"密码至少 {MIN_PASSWORD} 位"
LONG_PASSWORD = f"密码最多 {MAX_PASSWORD} 位"
SAME_AS_NAME = "密码不能和用户名相同"
NAME_TAKEN = "用户名已存在"
BAD_INVITE = "邀请码无效、已过期或已被使用"
BAD_CODE = "邀请码只能用 4–32 位字母、数字、下划线或横线"
CODE_TAKEN = "这个邀请码已存在"
BAD_DAYS = f"有效天数要在 1 到 {MAX_INVITE_DAYS} 之间"
BAD_USES = f"可用次数要在 1 到 {MAX_INVITE_USES} 之间"
BAD_LOGIN = "用户名或密码错误"
LOCKED = "密码错误次数过多，请 15 分钟后再试"
TOO_MANY = "尝试次数过多，请 15 分钟后再试"
SIGNUP_TOO_FAST = "这个网络注册太频繁，请稍后再试"
DISABLED = "这个账号已停用，请联系管理员"
WRONG_OLD = "原密码不正确"
LAST_ADMIN = "至少要保留一个管理员"
NO_USER = "用户不存在"


class AuthError(Exception):
    """使用者操作被拒绝。讯息是简体中文，可以直接显示。"""


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def public(user: dict[str, Any] | None) -> dict[str, Any] | None:
    """去掉 password_hash 的使用者资料。"""
    if user is None:
        return None
    return {k: v for k, v in user.items() if k != "password_hash"}


def _load_hash(raw: Any) -> dict[str, Any]:
    """password_hash 可以是 hash_password 的结果，也可以是它的 JSON 字符串；读不出来返回 {}（核对必失败）。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _valid_hash(stored: dict[str, Any]) -> bool:
    return all(stored.get(k) not in (None, "") for k in ("salt", "hash", "n", "r", "p"))


class _Throttle:
    """窗口内失败 limit 次就把这个键锁 LOCK_SECONDS 秒（做法同 auth.Gate）。只放在内存里。"""

    def __init__(self, limit: int, clock: Callable[[], float]) -> None:
        self.limit = limit
        self.clock = clock
        self._lock = threading.Lock()
        self._fails: dict[Hashable, list[float]] = {}
        self._until: dict[Hashable, float] = {}

    def locked(self, key: Hashable) -> bool:
        with self._lock:
            return self._until.get(key, 0) > self.clock()

    def fail(self, key: Hashable) -> None:
        with self._lock:
            now = self.clock()
            recent = [t for t in self._fails.get(key, []) if now - t < FAIL_WINDOW] + [now]
            self._fails[key] = recent
            if len(recent) >= self.limit:
                self._until[key] = now + LOCK_SECONDS
                self._fails.pop(key, None)
            if len(self._fails) + len(self._until) > MAX_TRACKED:
                self._fails = {k: v for k, v in self._fails.items() if v and now - v[-1] < FAIL_WINDOW}
                self._until = {k: v for k, v in self._until.items() if v > now}

    def clear(self, key: Hashable) -> None:
        with self._lock:
            self._fails.pop(key, None)
            self._until.pop(key, None)

    def clear_where(self, match: Callable[[Any], bool]) -> None:
        """清掉符合条件的所有键的计数和锁。"""
        with self._lock:
            self._fails = {k: v for k, v in self._fails.items() if not match(k)}
            self._until = {k: v for k, v in self._until.items() if not match(k)}


def _ip(ip: Any) -> str:
    """计数用的地址键；没给（命令行、测试）就是 ""，也算一个地址。"""
    return ip.strip() if isinstance(ip, str) else ""


class UserService:
    def __init__(self, storage: Storage, *, clock: Callable[[], float] = time.time, session_days: int = 14) -> None:
        if int(session_days) < 1:
            raise ValueError("session_days 至少是 1")
        self.storage = storage
        self.clock = clock
        self.session_days = int(session_days)
        self.ttl = self.session_days * 86400
        self._admin_lock = threading.Lock()         # 「至少保留一个管理员」的先查再改
        self._by_name_ip = _Throttle(MAX_FAILS, clock)          # 键：(小写用户名, ip)
        self._by_ip = _Throttle(MAX_IP_FAILS, clock)            # 键：ip
        self._bad_invites = _Throttle(MAX_INVITE_FAILS, clock)  # 键：ip
        self._signups = Quota(MAX_SIGNUPS_PER_IP, SIGNUP_WINDOW, clock)     # 键：ip（注册成功才算）
        self._dummy: dict[str, Any] | None = None
        # 鉴权缓存：键是 token 的 SHA-256；值是 (使用者资料, 缓存到期时间)。
        # 到期时间取「5 秒后」和「会话到期时间」中较早的那个。改动使用者或会话的入口都会清掉相关条目。
        self.auth_cache_ttl = AUTH_CACHE_SECONDS
        self.auth_cache_max = AUTH_CACHE_MAX
        self._auth_cache: dict[str, tuple[dict[str, Any], float]] = {}
        self._auth_lock = threading.Lock()
        self._auth_epoch = 0                # 每次清缓存加一：读库期间发生过清除，这次读到的结果就不放进缓存

    def _now(self) -> int:
        return int(self.clock())

    # ---- 检查 ----

    @staticmethod
    def _check_username(username: Any) -> str:
        if not isinstance(username, str) or not USERNAME_RE.fullmatch(username.strip()):
            raise AuthError(BAD_NAME)
        return username.strip().lower()

    @staticmethod
    def _check_password(password: Any, username: str) -> str:
        if not isinstance(password, str) or len(password) < MIN_PASSWORD:
            raise AuthError(SHORT_PASSWORD)
        if len(password) > MAX_PASSWORD:
            raise AuthError(LONG_PASSWORD)
        if password.lower() == username.lower():
            raise AuthError(SAME_AS_NAME)
        return password

    @staticmethod
    def _check_display_name(display_name: Any) -> str:
        if display_name is None:
            return ""
        if not isinstance(display_name, str):
            raise AuthError("显示名称要填文字")
        name = display_name.strip()
        if len(name) > MAX_DISPLAY_NAME:
            raise AuthError(f"显示名称最多 {MAX_DISPLAY_NAME} 个字")
        return name

    def _require(self, uid: int) -> dict[str, Any]:
        user = self.storage.get_user(uid)
        if user is None:
            raise AuthError(NO_USER)
        return user

    # ---- 注册与新增 ----

    def register(self, invite: str, username: str, password: str, display_name: str = "",
                 ip: str = "") -> dict[str, Any]:
        """凭邀请码注册成 member。邀请码不分大小写（一律转大写）。

        顺序：格式 → 这个地址没被锁 → 邀请码还能用（只查不消耗，条件和认领完全相同；无效的话和用户名存不存在
        无关，都是同一句）→ 用户名没被用 → 用掉一次（条件 UPDATE）→ 建使用者（建失败就把这一次还回去）
        → 记下是谁用的。同一地址填错邀请码 10 次锁 15 分钟。
        """
        name = self._check_username(username)
        self._check_password(password, name)
        display = self._check_display_name(display_name)
        where = _ip(ip)
        if self._bad_invites.locked(where):
            raise AuthError(TOO_MANY)
        # 共用的邀请码可能外流或被猜到：同一地址一小时最多注册成功 MAX_SIGNUPS_PER_IP 个。
        # 先占一个名额（检查和占用是同一步），注册没成功就还回去：失败的注册不算
        if not self._signups.take(where):
            raise AuthError(SIGNUP_TOO_FAST)
        try:
            uid = self._register(invite, name, password, display, where)
        except BaseException:
            self._signups.give_back(where)
            raise
        return public(self.storage.get_user(uid))

    def _register(self, invite: Any, name: str, password: str, display: str, where: str) -> int:
        code = invite.strip().upper() if isinstance(invite, str) else ""
        now = self._now()
        if not code or not self.storage.invite_usable(code, now):
            self._bad_invites.fail(where)
            raise AuthError(BAD_INVITE)
        if self.storage.find_user(name) is not None:
            raise AuthError(NAME_TAKEN)
        stored = json.dumps(hash_password(password))        # 先算好哈希，用掉一次到建好之间越短越好
        if not self.storage.claim_invite(code, now):
            self._bad_invites.fail(where)                   # 刚好被别人抢先用满
            raise AuthError(BAD_INVITE)
        try:
            uid = self.storage.create_user(name, stored, display, "member", now)
        except BaseException as e:
            self._give_back(code)
            if isinstance(e, StorageError):
                raise AuthError(str(e)) from None           # 同时有人注册了同名：「用户名已存在」
            raise
        try:
            self.storage.record_invite_use(code, uid, now)
        except DatabaseError:
            pass        # 使用者已经建好、次数也算了，只是少记了是谁用的，不能因此让注册失败
        return uid

    def _give_back(self, code: str) -> None:
        try:
            self.storage.release_invite(code)
        except DatabaseError:
            pass                    # 还不回去也不盖掉原来的错误；最多少一次名额，管理员可以再发

    def add_user(self, username: str, password: str, role: str = "member", display_name: str = "") -> dict[str, Any]:
        """直接新增使用者（命令行用，不需要邀请码）。"""
        name = self._check_username(username)
        self._check_password(password, name)
        display = self._check_display_name(display_name)
        if role not in USER_ROLES:
            raise AuthError("角色不对")
        try:
            uid = self.storage.create_user(name, json.dumps(hash_password(password)), display, role, self._now())
        except StorageError as e:
            raise AuthError(str(e)) from None
        return public(self.storage.get_user(uid))

    # ---- 登录与会话 ----

    def _dummy_hash(self) -> dict[str, Any]:
        """用户名不存在时也算一次哈希，让「没有这个人」和「密码错」花的时间差不多。"""
        if self._dummy is None:
            self._dummy = hash_password(secrets.token_hex(16))
        return self._dummy

    def _locked(self, name: str, where: str) -> bool:
        return self._by_name_ip.locked((name, where)) or self._by_ip.locked(where)

    def _failed(self, name: str, where: str) -> None:
        self._by_name_ip.fail((name, where))
        self._by_ip.fail(where)

    def login(self, username: str, password: str, ip: str = "") -> tuple[str, dict[str, Any]]:
        """返回 (token, 使用者)。

        锁定：同一（用户名, ip）15 分钟错 5 次，或同一 ip 不分用户名错 20 次，锁 15 分钟。
        成功登录清掉这一对（用户名, ip）的计数（ip 的总计数不清）。
        """
        name = username.strip().lower() if isinstance(username, str) else ""
        where = _ip(ip)
        if self._locked(name, where):
            raise AuthError(LOCKED)
        user = self.storage.find_user(name) if name else None
        ok = isinstance(password, str) and len(password) <= MAX_LOGIN_PASSWORD
        stored = _load_hash(user["password_hash"]) if user is not None else self._dummy_hash()
        ok = verify_password(password, stored) if ok else False
        if not ok or user is None:
            self._failed(name, where)
            raise AuthError(BAD_LOGIN)
        if user["status"] != "active":
            raise AuthError(DISABLED)                       # 密码对了才说停用，不替别人确认账号存在
        self._by_name_ip.clear((name, where))
        now = self._now()
        token = secrets.token_urlsafe(32)
        self.storage.purge_sessions(now)
        self.storage.add_session(token_hash(token), user["id"], now, now + self.ttl)
        self.storage.update_user(user["id"], last_login_at=now)
        user["last_login_at"] = now
        return token, public(user)

    # ---- 鉴权缓存 ----

    def _recall(self, digest: str, now: float) -> dict[str, Any] | None:
        with self._auth_lock:
            hit = self._auth_cache.get(digest)
            if hit is None:
                return None
            if hit[1] <= now:
                del self._auth_cache[digest]
                return None
            return dict(hit[0])

    def _remember(self, digest: str, user: dict[str, Any], valid_until: float, epoch: int | None = None) -> None:
        with self._auth_lock:
            if epoch is not None and epoch != self._auth_epoch:
                return
            self._auth_cache.pop(digest, None)
            self._auth_cache[digest] = (dict(user), valid_until)
            while len(self._auth_cache) > self.auth_cache_max:
                del self._auth_cache[next(iter(self._auth_cache))]       # 字典按放入顺序：先删最旧的

    def _forget(self, digest: str) -> None:
        with self._auth_lock:
            self._auth_epoch += 1
            self._auth_cache.pop(digest, None)

    def _forget_user(self, uid: int, except_hash: str | None = None) -> None:
        with self._auth_lock:
            self._auth_epoch += 1
            for key in [k for k, (u, _) in self._auth_cache.items()
                        if int(u["id"]) == int(uid) and k != except_hash]:
                del self._auth_cache[key]

    def clear_auth_cache(self) -> None:
        with self._auth_lock:
            self._auth_epoch += 1
            self._auth_cache.clear()

    def user_for(self, token: str | None) -> dict[str, Any] | None:
        """token 对应的使用者；过期、使用者不在或已停用就删掉会话、返回 None。剩不到一半效期时延长。
        5 秒内同一个 token 不再查库（退出登录、停用、改角色、改密码都会立刻清掉缓存）。"""
        if not token or not isinstance(token, str):
            return None
        digest = token_hash(token)
        cached = self._recall(digest, self.clock())
        if cached is not None:
            return cached
        epoch = self._auth_epoch
        session = self.storage.get_session(digest)
        if session is None:
            return None
        now = self._now()
        if session["expires_at"] <= now:
            self.storage.delete_session(digest)
            return None
        user = self.storage.get_user(session["user_id"])
        if user is None or user["status"] != "active":
            self.storage.delete_session(digest)
            return None
        expires = session["expires_at"]
        if expires - now < self.ttl / 2:
            self.storage.touch_session(digest, now, now + self.ttl)
            expires = now + self.ttl
        self._remember(digest, public(user), min(self.clock() + self.auth_cache_ttl, expires), epoch)
        return public(user)

    def logout(self, token: str | None) -> None:
        if token and isinstance(token, str):
            digest = token_hash(token)
            self.storage.delete_session(digest)
            self._forget(digest)

    # ---- 密码 ----

    def change_password(self, uid: int, old: str, new: str, keep_token: str | None = None, ip: str = "") -> None:
        """本人改密码。旧密码错和登录失败算在同一个（用户名, ip）计数里，也受同样的锁。
        成功后这个人的其他会话全部失效（keep_token 那一个留着）。"""
        user = self._require(uid)
        name, where = user["username"], _ip(ip)
        if self._locked(name, where):
            raise AuthError(LOCKED)
        if not isinstance(old, str) or len(old) > MAX_LOGIN_PASSWORD \
                or not verify_password(old, _load_hash(user["password_hash"])):
            self._failed(name, where)
            raise AuthError(WRONG_OLD)
        self._check_password(new, name)
        self.storage.update_user(uid, password_hash=json.dumps(hash_password(new)), password_changed_at=self._now())
        keep = token_hash(keep_token) if keep_token else None
        self.storage.delete_user_sessions(uid, except_hash=keep)
        self._forget_user(uid, except_hash=keep)
        if keep:
            self._forget(keep)              # 留下的这个会话也重新读一次（资料已经改过）
        self._by_name_ip.clear((name, where))

    def reset_password(self, uid: int) -> str:
        """管理员重置：产生 12 位临时密码（返回给管理员转交本人），这个人所有会话失效、各地址的锁定清零。"""
        user = self._require(uid)
        name = user["username"]
        temp = name
        while temp.lower() == name.lower():
            temp = "".join(secrets.choice(TEMP_ALPHABET) for _ in range(TEMP_LENGTH))
        self.storage.update_user(uid, password_hash=json.dumps(hash_password(temp)), password_changed_at=self._now())
        self.storage.delete_user_sessions(uid)
        self._forget_user(uid)
        self._by_name_ip.clear_where(lambda key: key[0] == name)
        return temp

    # ---- 角色与状态（管理员操作）----

    def _would_remove_last_admin(self, user: dict[str, Any], role: str, status: str) -> bool:
        stays = role == "admin" and status == "active"
        was = user["role"] == "admin" and user["status"] == "active"
        return was and not stays and self.storage.count_users(role="admin", status="active") <= 1

    def set_status(self, uid: int, status: str, actor_id: int) -> dict[str, Any]:
        """停用时这个人的会话全部结束。不能改自己；不能停用最后一个在用的管理员。"""
        if status not in USER_STATUSES:
            raise AuthError("状态不对")
        with self._admin_lock:
            user = self._require(uid)
            if int(user["id"]) == int(actor_id):
                raise AuthError("不能修改自己的状态")
            if self._would_remove_last_admin(user, user["role"], status):
                raise AuthError(LAST_ADMIN)
            self.storage.update_user(uid, status=status)
            if status != "active":
                self.storage.delete_user_sessions(uid)
            self._forget_user(uid)
        return public(self.storage.get_user(uid))

    def delete_user(self, uid: int, actor_id: int) -> dict[str, Any]:
        """删掉使用者（名下的号由调用方先解绑）。不能删自己；不能删最后一个在用的管理员。返回删之前的公开资料。"""
        with self._admin_lock:
            user = self._require(uid)
            if int(user["id"]) == int(actor_id):
                raise AuthError("不能删除自己")
            if self._would_remove_last_admin(user, "member", "disabled"):
                raise AuthError(LAST_ADMIN)
            self.storage.delete_user(uid)
            self._forget_user(uid)
            self._by_name_ip.clear_where(lambda key: key[0] == user["username"])
        return public(user) or {}

    def set_role(self, uid: int, role: str, actor_id: int) -> dict[str, Any]:
        """不能改自己；不能让在用的管理员变成 0 个。"""
        if role not in USER_ROLES:
            raise AuthError("角色不对")
        with self._admin_lock:
            user = self._require(uid)
            if int(user["id"]) == int(actor_id):
                raise AuthError("不能修改自己的角色")
            if self._would_remove_last_admin(user, role, user["status"]):
                raise AuthError(LAST_ADMIN)
            self.storage.update_user(uid, role=role)
            self._forget_user(uid)
        return public(self.storage.get_user(uid))

    # ---- 邀请码 ----

    @staticmethod
    def _check_invite_code(code: Any) -> str:
        if not isinstance(code, str) or not INVITE_CODE_RE.fullmatch(code.strip()):
            raise AuthError(BAD_CODE)
        return code.strip().upper()

    @staticmethod
    def _check_limit(value: Any, high: int, message: str) -> int | None:
        """None 表示不限；否则要是 1 到 high 的整数（也收数字字符串）。"""
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise AuthError(message)
        try:
            number = int(value)
        except ValueError:
            raise AuthError(message) from None
        if not 1 <= number <= high:
            raise AuthError(message)
        return number

    def create_invite(self, actor_id: int, note: str = "", days: int | None = 7, code: str | None = None,
                      max_uses: int | None = 1) -> dict[str, Any]:
        """产生邀请码。

        code=None：系统产生 12 位大写英数；自订的码 4–32 位字母、数字、下划线或横线，存成大写（注册时不分大小写）。
        days=None：永不过期，否则 1–3650 天；max_uses=None：不限次数，否则 1 次以上（默认 1 次）。
        """
        days = self._check_limit(days, MAX_INVITE_DAYS, BAD_DAYS)
        max_uses = self._check_limit(max_uses, MAX_INVITE_USES, BAD_USES)
        custom = None if code is None else self._check_invite_code(code)
        if not isinstance(note, str):
            raise AuthError("备注要填文字")
        note = note.strip()
        if len(note) > MAX_NOTE:
            raise AuthError(f"备注最多 {MAX_NOTE} 个字")
        now = self._now()
        expires = None if days is None else now + days * 86400
        if custom is not None:
            try:
                self.storage.create_invite(custom, note, actor_id, now, expires, max_uses)
            except StorageError:
                raise AuthError(CODE_TAKEN) from None
            return self.storage.get_invite(custom)
        for attempt in range(5):
            generated = "".join(secrets.choice(INVITE_ALPHABET) for _ in range(INVITE_LENGTH))
            try:
                self.storage.create_invite(generated, note, actor_id, now, expires, max_uses)
            except StorageError:
                if attempt == 4:
                    raise
                continue                                    # 撞码（几乎不可能）：换一个
            return self.storage.get_invite(generated)
        raise AssertionError("unreachable")

    def list_invites(self) -> list[dict[str, Any]]:
        return self.storage.list_invites()

    def revoke_invite(self, code: str) -> bool:
        code = code.strip().upper() if isinstance(code, str) else ""
        return bool(code) and self.storage.revoke_invite(code)

    # ---- 初始管理员 ----

    def ensure_bootstrap_admin(self, path: str | Path) -> bool:
        """读 DPAPI 包住的 JSON {"username", "password_hash", "invite"（可选）}，建初始管理员和初始邀请码。

        - 管理员：库里还没有任何使用者时才建；建了返回 True，其他情况返回 False。
        - 邀请码 invite = {"code", "max_uses", "days"}（max_uses / days 是 null 或没写＝不限次数 / 永不过期）：
          只建一次——这个码不存在、而且以前没自动建过（记在设置 global / bootstrap_invite_done，值是码）。
          管理员之后作废或删掉它，重启也不会再建；管理员早就存在（使用者不是 0 个）时照样会补建。
        文件不存在什么都不做；读不出来、内容不对只记一笔警告（不含文件内容），不报错。
        """
        path = Path(path)
        if not path.is_file():
            return False
        try:
            data = json.loads(dpapi_unprotect(path.read_bytes()).decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("not an object")
        except Exception:  # noqa: BLE001 — 解不开、不是 JSON：一律当成坏文件
            self._warn_bootstrap(path)
            return False
        created = self._bootstrap_admin(data, path) if self.storage.count_users() == 0 else False
        if "invite" in data and self.storage.count_users() > 0:     # 没有管理员就先不发码
            self._bootstrap_invite(data, path)
        return created

    def _warn_bootstrap(self, path: Path) -> None:
        self.storage.log("warn", f"初始管理员文件 {path.name} 读不出来，已跳过（请重新生成）")

    def _bootstrap_admin(self, data: dict[str, Any], path: Path) -> bool:
        try:
            name = self._check_username(data.get("username"))
            stored = _load_hash(data.get("password_hash"))
            if not _valid_hash(stored):
                raise ValueError("password_hash")
        except (AuthError, ValueError):
            self._warn_bootstrap(path)
            return False
        try:
            self.storage.create_user(name, json.dumps(stored), "", "admin", self._now())
        except StorageError:
            return False                                    # 另一个程序刚好同时建好了
        self.storage.log("info", f"已建立初始管理员：{name}")
        return True

    def _bootstrap_invite(self, data: dict[str, Any], path: Path) -> None:
        spec = data.get("invite")
        try:
            if not isinstance(spec, dict):
                raise AuthError(BAD_CODE)
            code = self._check_invite_code(spec.get("code"))
            days = self._check_limit(spec.get("days"), MAX_INVITE_DAYS, BAD_DAYS)
            max_uses = self._check_limit(spec.get("max_uses"), MAX_INVITE_USES, BAD_USES)
        except AuthError:
            self.storage.log("warn", f"初始管理员文件 {path.name} 里的邀请码设置不对，已跳过")
            return
        if self.storage.get_setting(BOOTSTRAP_INVITE_SCOPE, BOOTSTRAP_INVITE_DONE) == code:
            return                                          # 建过了：作废或删掉的都不再建
        if self.storage.get_invite(code) is None:
            now = self._now()
            try:
                self.storage.create_invite(code, "初始邀请码", self._bootstrap_actor(data.get("username")), now,
                                           None if days is None else now + days * 86400, max_uses)
                self.storage.log("info", "已建立初始邀请码")
            except StorageError:
                pass                                        # 另一个程序刚好同时建好了
        self.storage.set_setting(BOOTSTRAP_INVITE_SCOPE, BOOTSTRAP_INVITE_DONE, code)

    def _bootstrap_actor(self, username: Any) -> int:
        """初始邀请码记在文件里那位管理员名下；找不到就记在第一个在用的管理员名下。"""
        user = self.storage.find_user(username) if isinstance(username, str) else None
        if user is not None:
            return int(user["id"])
        admins = [u for u in self.storage.list_users() if u["role"] == "admin" and u["status"] == "active"]
        return int(admins[0]["id"]) if admins else 0
