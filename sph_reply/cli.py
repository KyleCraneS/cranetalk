"""命令行入口。平时用 `sph-reply web` 打开网页平台（多账号、平台用户登录）；
`adduser`、`passwd <用户名>` 管平台用户；`platform-probe <平台>` 是本机用真号采样抖音／快手／小红书响应的命令；
sync、send 等其余命令是旧的单账号命令，用于排查和脚本。"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any

from . import generator, service
from .auth import dpapi_unprotect, hash_password
from .browser.cdp import BrowserError
from .platforms.login import LoginError
from .client import AuthExpired, ChannelsClient, ChannelsError
from .config import DEFAULTS, PLATFORMS, load_config, merge_config
from .db import DatabaseError, connect_mysql, ensure_mysql_database
from .demo import DemoClient, seed_history, seed_meta
from .export import STATUS_LABEL, fmt_time, write_csv
from .platforms import CLIENT_PLATFORMS
from .platforms.caps import needs_browser
from .service import ActionError
from .store import Storage, StorageError, Store
from .users import MIN_PASSWORD, AuthError, UserService


LOCKED_COMMANDS = ("sync", "approve", "skip", "edit", "redraft")      # web、run、send 自己拿锁
LOOPBACK = ("127.0.0.1", "localhost", "::1")
# 数据放哪里：共用的业务库 shared_db，表名前缀 sph_（正式）或 sph_test_（整合测试）；
# 旧的专用库 sph_reply / sph_reply_test（不加前缀）留着给日后迁移。除此之外一律不连；对 shared_db 绝不建库。
SHARED_DATABASE = "shared_db"
PRODUCTION_PREFIX, TEST_PREFIX = "sph_", "sph_test_"
PRODUCTION_DATABASE = "sph_reply"
ALLOWED_DATABASES = (PRODUCTION_DATABASE, "sph_reply_test")
ONLY_ALLOWED = "只允许连接 shared_db（sph_ 前缀）或 sph_reply"
DEMO_DB = "demo-multi.db"               # 示范模式的多账号库：每次启动重建，不碰旧的 demo.db
DEMO_SYNC_SECONDS = 20                  # 示范模式每 20 秒同步一次（每次冒出一条新评论）
# 示范数据：(擁有者, 平台账号 ID, 暱称)。demo 是管理员（两个号），staff 是成员（一个号）
DEMO_ACCOUNTS = (("demo", "v2_demo_a@finder", "理财小课堂"), ("demo", "v2_demo_b@finder", "好物分享"),
                 ("staff", "v2_demo_c@finder", "门店日常"))


class AlreadyRunning(Exception):
    """同一份数据已经有一个常驻进程在用。"""


class SetupError(Exception):
    """启动前的设置问题（讯息是简体中文，可以直接显示）。"""


def _under(root: Path, path: str | Path) -> Path:
    """配置里的相对路径按项目文件夹算。"""
    p = Path(path)
    return p if p.is_absolute() else Path(root) / p


def read_secret(path: Path) -> str:
    """读数据库密码：.dpapi 文件用 Windows DPAPI 解开（部署脚本写的），其他文件直接读文字。不打印内容。"""
    try:
        raw = path.read_bytes()
    except OSError:
        raise SetupError(f"读不到数据库密码（{path}）。服务器上由部署脚本写入；本机请先放好这个文件") from None
    try:
        text = (dpapi_unprotect(raw) if path.suffix.lower() == ".dpapi" else raw).decode("utf-8").strip()
    except (OSError, UnicodeDecodeError):
        raise SetupError(f"数据库密码文件解不开（{path.name}）：DPAPI 文件只能在写入它的那台电脑上读") from None
    if not text:
        raise SetupError(f"数据库密码文件是空的（{path.name}）")
    return text


def open_storage(file_cfg: dict[str, Any], root: Path) -> Storage:
    """按 [db] 打开数据库并建好（只会补齐，不删不改）表。表名都加上 [db] table_prefix。

    sqlite：<root>/data/sph.db，前缀默认空字符串（本机、示范和以前一样）。
    mysql 只允许这几种组合（库名不分大小写，前缀要一字不差）：
    - shared_db ＋ 前缀 sph_：正式数据，只有设了环境变量 SPH_PRODUCTION=1 的程序（服务器的 start.cmd）能连；
    - shared_db ＋ 前缀 sph_test_：整合测试；
    - sph_reply（要 SPH_PRODUCTION=1）、sph_reply_test ＋ 不加前缀：旧的专用库，留给日后迁移。
    其他一律拒绝（连密码都不读）。设了 SPH_PRODUCTION=1 时反过来只准连正式数据（shared_db＋sph_、sph_reply），
    测试数据（shared_db＋sph_test_、sph_reply_test）也拒绝。shared_db 是共用的业务库：绝不建库，程序只碰自己前缀的表。
    旧的专用库会先尽量建库（账号没有建库权限也没关系，库可能早就有了），再连上建表。部署脚本的冒烟测试也走这里。"""
    db = {**DEFAULTS["db"], **(file_cfg.get("db") or {})}
    root = Path(root)
    backend = str(db.get("backend") or "sqlite").strip().lower()
    prefix = db.get("table_prefix", "")
    if backend == "sqlite":
        return Storage.sqlite(root / "data" / "sph.db", table_prefix=prefix)
    if backend != "mysql":
        raise SetupError(f"[db] backend 只能是 sqlite 或 mysql，现在是「{backend}」")
    # 白名单：库名一律转小写；前缀不做任何修整，必须一字不差
    name = str(db.get("database") or "").strip().lower()
    shared = name == SHARED_DATABASE
    if shared:
        allowed = prefix in (PRODUCTION_PREFIX, TEST_PREFIX)
        production = prefix == PRODUCTION_PREFIX
    else:
        allowed = name in ALLOWED_DATABASES and prefix == ""
        production = name == PRODUCTION_DATABASE
    if not allowed:
        raise SetupError(f"{ONLY_ALLOWED}（[db] database 现在是「{name}」、table_prefix 是 {prefix!r}；"
                         f"shared_db 只能配 table_prefix = \"{PRODUCTION_PREFIX}\"（正式）或 \"{TEST_PREFIX}\"（测试）"
                         "，sph_reply / sph_reply_test 不加前缀）")
    if not production and os.environ.get("SPH_PRODUCTION") == "1":
        # 正式环境（服务器的 start.cmd）只连正式数据：配错成测试数据的话，平台照常开着、却写进测试表，
        # 而整合测试随时会清空测试表
        raise SetupError("正式环境（SPH_PRODUCTION=1）只能连正式数据：shared_db ＋ table_prefix = "
                         f"\"{PRODUCTION_PREFIX}\"（或旧的 sph_reply 不加前缀）；现在配的是测试数据"
                         f"（[db] database「{name}」、table_prefix {prefix!r}）")
    if production and os.environ.get("SPH_PRODUCTION") != "1":
        if shared:
            raise SetupError("本机不能连正式数据（shared_db 库、sph_ 前缀）：只有服务器上设了 SPH_PRODUCTION=1 的程序可以。"
                             f"本机测试请把 [db] table_prefix 改成 \"{TEST_PREFIX}\"")
        raise SetupError("本机不能连正式库 sph_reply（只有服务器上设了 SPH_PRODUCTION=1 的程序可以）。"
                         "本机测试请用 sph_reply_test")
    host, user = str(db.get("host") or "").strip(), str(db.get("user") or "").strip()
    if not host or not user:
        raise SetupError("[db] 用 mysql 时要填 host、user")
    try:
        port = int(db.get("port") or 3306)
    except (TypeError, ValueError):
        raise SetupError("[db] port 要填数字") from None
    password = read_secret(_under(root, db.get("password_file") or DEFAULTS["db"]["password_file"]))
    create_error: DatabaseError | None = None
    if not shared:                          # 只对旧的专用库尝试建库；shared_db 绝不建库
        try:
            ensure_mysql_database(host, port, user, password, name)
        except DatabaseError as e:
            create_error = e
    database = connect_mysql(host, port, user, password, name, table_prefix=prefix)
    try:
        return Storage(database)
    except BaseException as e:
        database.close()
        if create_error is not None and isinstance(e, DatabaseError) and not isinstance(e, StorageError):
            raise create_error from e       # 建库那一步的讯息更有用（例如「账号没有建库权限，请在 RDS 控制台建立」）
        raise


def platform_client(platform: str) -> Any:
    """多账号引擎和扫码登录用的平台客户端。登录状态加密存在数据库里，不写 session.json。"""
    if platform == "channels":
        return ChannelsClient()
    raise ActionError("这个平台即将支持")


def password_problem(password: str, username: str) -> str:
    """平台用户密码的问题（规则就是 UserService 的，不另写一份）。没问题返回空字符串。"""
    try:
        UserService._check_password(password, username)
    except AuthError as e:
        return str(e)
    return ""


def seed_demo(storage: Storage, users: UserService, cipher: Any, now: int) -> tuple[int, str]:
    """示范数据：管理员 demo（两个号）、成员 staff（一个号），每个号灌两周历史。
    返回 (demo 的使用者 id, staff 的密码)。密码每次随机：只在这次示范有效，启动时印出来。"""
    owners = {"demo": users.add_user("demo", secrets.token_urlsafe(18), role="admin", display_name="演示管理员")["id"]}
    staff_password = secrets.token_urlsafe(9)
    seeded: list[int] = []
    owners["staff"] = users.add_user("staff", staff_password, display_name="演示成员")["id"]
    for owner, uid, nickname in DEMO_ACCOUNTS:
        aid, _ = storage.upsert_account("channels", uid, nickname, "", now, owner_id=owners[owner])
        storage.save_session(aid, {"demo": True, "finder_username": uid, "nickname": nickname}, cipher, now)
        seed_history(storage.view(aid), now)
        seeded.append(int(aid))
    # 分组、备注、运营人：让账号页在示范里一打开就有东西看（staff 是第一个号的运营人）
    seed_meta(storage, seeded, int(owners["demo"]), int(owners["staff"]), now)
    return int(owners["demo"]), staff_password


def browser_needed(file_cfg: dict[str, Any]) -> bool:
    """开放的平台（配置 [platforms] enabled 里、而且已经有客户端，和 AccountManager.enabled_platforms 同一个规则）
    里有没有要服务器上浏览器的。只开视频号时没有（不建浏览器池、不找 chrome）；开了抖音就有。"""
    return any(p in CLIENT_PLATFORMS and needs_browser(p) for p in file_cfg["platforms"]["enabled"])


def make_pool(file_cfg: dict[str, Any], root: Path) -> Any:
    """一个进程只建一个浏览器池（资料夹根有独占锁）：交给 AccountManager 持有，web 和所有引擎共用，
    它在 start() 时起、stop() 时关。开放的平台里没有要浏览器的就不建（返回 None），[browser] 也不读：
    只开视频号时 [browser] 写错不影响启动。要建时 [browser] 写错给清楚的错误（SetupError，启动时就看得到）。"""
    if not browser_needed(file_cfg):
        return None
    from .browser.pool import BrowserPool
    try:
        return BrowserPool(file_cfg, root)
    except ValueError as e:
        raise SetupError(str(e)) from None


def start_manager(storage: Storage, file_cfg: dict[str, Any], cipher: Any, *, client_factory: Any, demo: bool,
                  engine_options: dict[str, Any], pool: Any = None) -> Any:
    """建 AccountManager 并启动所有号的引擎。engine_options（start_paused、sync_interval）交给每个引擎，
    之后扫码新绑的号也一样。pool：这个进程唯一的浏览器池，交给 AccountManager 持有（它负责起和关）。"""
    from .accounts import AccountManager
    manager = AccountManager(storage, file_cfg, client_factory=client_factory, cipher=cipher, demo=demo,
                             engine_options=engine_options, pool=pool)
    try:
        manager.start()
    except BaseException:
        manager.stop()                  # 起到一半（例如浏览器池起不来）：已经起的引擎和浏览器都收掉
        raise
    return manager


def acquire_lock(path: Path) -> Any:
    """拿一把跨进程的锁，返回要一直拿着的文件对象（关闭或进程退出时自动释放）。

    两个进程同时自动发送会让同一条评论被回两次，所以网页平台、run、send 都要先拿这把锁。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+b")
    try:
        if sys.platform == "win32":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        raise AlreadyRunning() from None
    return f


def allowed_hosts(web: dict[str, Any], port: int) -> set[str]:
    """浏览器访问时 Host 头允许是哪些。本机两个写法之外，加上配置里的公网地址或域名。"""
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    hosts.update(str(h).strip() for h in web.get("public_hosts", []) if str(h).strip())
    return hosts


def short(comment_id: str) -> str:
    return comment_id[-6:]


class App:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.root = Path(args.dir).resolve()
        self.file_cfg = load_config(self.root / "config.toml")
        key_file = self.file_cfg["ai"].get("api_key_file", "")
        if key_file and not Path(key_file).is_absolute():
            self.file_cfg["ai"]["api_key_file"] = str(self.root / key_file)     # 相对路径按项目文件夹算
        dl_dir = self.file_cfg["downloads"]["dir"]
        if dl_dir and not Path(dl_dir).is_absolute():
            self.file_cfg["downloads"]["dir"] = str(self.root / dl_dir)         # 同上，相对项目文件夹
        mat_dir = self.file_cfg["blogger"].get("material_dir", "")
        if mat_dir and not Path(mat_dir).is_absolute():
            self.file_cfg["blogger"]["material_dir"] = str(self.root / mat_dir)  # 素材临时目录，同上
        img_dir = self.file_cfg["comment_images"]["dir"]
        if img_dir and not Path(img_dir).is_absolute():
            self.file_cfg["comment_images"]["dir"] = str(self.root / img_dir)   # 评论图片，同上
        self.data = self.root / "data"
        self.demo = bool(args.demo)
        self.db_path = self.data / ("demo.db" if self.demo else "comments.db")
        self.lock_path = self.db_path.with_name(self.db_path.name + ".lock")
        self._store: Store | None = None
        self._client: Any = None
        self._hold: list[str] = []

    # ---- 共用 ----

    @property
    def store(self) -> Store:
        """旧的单账号数据文件（sync、send 等命令用）。用到时才打开：网页平台和用户命令不碰它，
        否则在多账号文件里会多建一个「channels/local」幽灵账号。"""
        if self._store is None:
            self._store = Store(self.db_path)
        return self._store

    @property
    def cfg(self) -> dict[str, Any]:
        """文件配置，加上网页设置页里改过的值。"""
        return merge_config(self.file_cfg, self.store.get_setting("overrides", {}))

    def client(self) -> Any:
        if self._client is None:
            if self.demo:
                self._client = DemoClient()
            else:
                c = ChannelsClient(self.data / "session.json")
                if not c.load_session():
                    raise AuthExpired("还没有登录，请先执行 login")
                self._client = c
        return self._client

    def completer(self) -> generator.Completer | None:
        completer = generator.make_completer(self.file_cfg["ai"])
        if completer is None:
            print("（没有配置 AI 密钥，回复使用快捷回复或固定模板）")
        return completer

    def pick(self, ids: list[str], statuses: tuple[str, ...]) -> list[Any]:
        rows = []
        for i in ids:
            found = [r for r in self.store.find(i) if r["status"] in statuses]
            if len(found) != 1:
                labels = "／".join(STATUS_LABEL[s] for s in statuses)
                print(f"  找不到唯一符合的评论：{i}（需为{labels}，符合 {len(found)} 条）")
                continue
            rows.append(found[0])
        return rows

    def show(self, rows: list[Any]) -> None:
        if not rows:
            print("  （没有）")
        for r in rows:
            print(f"[{short(r['comment_id'])}] {STATUS_LABEL[r['status']]}  {fmt_time(r['created_at'])}"
                  f"  《{r['video_title'][:20] or '无标题作品'}》")
            print(f"    {r['nickname']}：{r['content']}")
            if r["draft"]:
                print(f"    回复：{r['draft']}")
            if r["reason"]:
                print(f"    原因：{r['reason']}")

    # ---- 命令 ----

    def cmd_web(self) -> int:
        """多账号网页平台：按 [db] 开数据库、每个绑定的号一个引擎、平台用户登录后才能用。
        [web] public = true 只决定能不能监听本机以外的地址；登录一律靠平台用户，不再要访问密码文件。"""
        import socket
        import threading
        import webbrowser

        import uvicorn

        from .web import create_app

        web = self.file_cfg["web"]
        port = self.args.port or int(web["port"])
        bind = str(web.get("host") or "127.0.0.1")
        if bind not in LOOPBACK:
            if self.demo:
                print("演示模式会自动以管理员登录，只能在本机使用：把 [web] host 改回 127.0.0.1。")
                return 1
            if not web.get("public"):
                print("只有 [web] public = true，才能监听本机以外的地址（平台用户登录后才能使用）。")
                return 1
        with socket.socket() as probe:
            try:
                probe.bind((bind, port))
            except OSError:
                print(f"端口 {port} 已被占用。评论助手可能已经在运行：打开 http://127.0.0.1:{port} 看看；"
                      f"或者换一个端口：sph-reply web --port {port + 1}")
                return 1
        options: dict[str, Any] = {"start_paused": True} if self.args.paused else {}
        storage, users, manager, demo_user, notes, lock = \
            self._demo_platform(options) if self.demo else self._platform(options)
        stop_blogger = threading.Event()
        blogger_loop: threading.Thread | None = None
        executor_loop: threading.Thread | None = None
        try:
            app = create_app(manager, allowed_hosts=allowed_hosts(web, port), users=users, demo_user_id=demo_user)
            # 评论博主的后台：写稿、清理「发出后没回报」的评论。守护线程，停止时 set 事件
            blogger_loop = threading.Thread(target=app.state.blogger_service.run_forever, args=(stop_blogger,),
                                            name="blogger-loop", daemon=True)
            blogger_loop.start()
            # 抖音服务器执行者：对平台里每个抖音号执行者读视频、发一级评论；没有执行者时什么都不做
            executor_loop = threading.Thread(target=app.state.blogger_executor.run_forever, args=(stop_blogger,),
                                             name="blogger-executor", daemon=True)
            executor_loop.start()
            url = f"http://127.0.0.1:{port}"
            print(f"评论助手已启动：{url}\n关闭这个窗口或按 Ctrl+C 停止。", flush=True)
            for line in notes:
                print(line, flush=True)
            if not self.args.no_open:
                threading.Timer(1.0, webbrowser.open, args=(url,)).start()
            # proxy_headers=False：不让 uvicorn 拿 X-Forwarded-For 改写来源地址（登录失败计数按真实地址算）
            uvicorn.run(app, host=bind, port=port, log_level="warning", proxy_headers=False)
        finally:
            stop_blogger.set()
            if blogger_loop is not None:
                blogger_loop.join(timeout=5)       # 等它写完手上这一条，别在它写库的时候把库关了
            if executor_loop is not None:
                executor_loop.join(timeout=5)
            manager.stop()
            storage.close()
            if lock is not None:
                lock.close()
        return 0

    def _platform(self, options: dict[str, Any]) -> tuple[Storage, UserService, Any, None, list[str], None]:
        from .crypto import SessionCipher
        storage = open_storage(self.file_cfg, self.root)
        notes: list[str] = []
        try:
            auth_cfg = self.file_cfg["auth"]
            users = UserService(storage, session_days=int(auth_cfg.get("session_days") or 14))
            if users.ensure_bootstrap_admin(_under(self.root, auth_cfg["bootstrap_file"])):
                notes.append("已按初始管理员文件建立管理员。")
            cipher = SessionCipher(_under(self.root, self.file_cfg["secrets"]["key_file"]))
            manager = start_manager(storage, self.file_cfg, cipher, client_factory=platform_client, demo=False,
                                    engine_options=options, pool=make_pool(self.file_cfg, self.root))
        except BaseException:
            storage.close()
            raise
        skipped = [PLATFORMS[p] for p in dict.fromkeys(self.file_cfg["platforms"]["enabled"])
                   if p in PLATFORMS and p not in manager.enabled_platforms]
        if skipped:
            notes.append(f"配置 [platforms] enabled 里的 {'、'.join(skipped)} 还没有读评论的客户端，先不开放（界面显示「即将支持」）。")
        if "channels" not in manager.enabled_platforms:
            notes.append("注意：配置 [platforms] enabled 里没有视频号（channels），已经绑定的视频号都不会启动。")
        if storage.count_users() == 0:
            notes.append("还没有任何用户：先运行 sph-reply adduser <用户名> --admin 建一个管理员。")
        if options.get("start_paused"):
            notes.append("所有账号的自动发送已暂停，在网页上恢复。")
        return storage, users, manager, None, notes, None

    def _demo_platform(self, options: dict[str, Any]) -> tuple[Storage, UserService, Any, int, list[str], Any]:
        """示范：每次启动重建 data/demo-multi.db（旧的单账号 demo.db 不碰），以管理员 demo 自动登录。"""
        from .crypto import SessionCipher
        lock = acquire_lock(self.data / (DEMO_DB + ".lock"))    # 另一个示范还开着时不能删它的库
        try:
            path = self.data / DEMO_DB
            for suffix in ("", "-journal", "-wal", "-shm"):
                Path(str(path) + suffix).unlink(missing_ok=True)
            storage = Storage.sqlite(path)
            try:
                users = UserService(storage)
                cipher = SessionCipher(self.data / "demo-multi.key")
                demo_user, staff_password = seed_demo(storage, users, cipher, int(time.time()))
                manager = start_manager(storage, self.file_cfg, cipher, client_factory=lambda platform: DemoClient(drip=True),
                                        demo=True, engine_options={**options, "sync_interval": DEMO_SYNC_SECONDS})
            except BaseException:
                storage.close()
                raise
        except BaseException:
            lock.close()
            raise
        notes = [f"演示模式：已自动以演示管理员 demo 登录（{len(DEMO_ACCOUNTS)} 个演示账号，数据每次启动重建）。",
                 f"演示成员 staff 的密码：{staff_password}",
                 "（这个密码只在这次演示有效；在网页上退出登录后可以用 staff 登录，看成员只看得到自己的号。）"]
        return storage, users, manager, demo_user, notes, lock

    def cmd_login(self) -> int:
        if self.demo:
            print("演示模式不需要登录。")
            return 0
        c = ChannelsClient(self.data / "session.json")
        try:
            if c.load_session():
                print(f"已登录：{c.nickname}")
                return 0
        except AuthExpired:
            print("之前的登录已失效，重新扫码。")
        debug = self.data / "login_debug.log"
        for state, info in c.login_steps():
            if state not in ("QR", "SUCCESS"):
                debug.parent.mkdir(parents=True, exist_ok=True)
                with debug.open("a", encoding="utf-8") as f:
                    f.write(f"{time.strftime('%H:%M:%S')} {state} {info}\n")
            if state == "QR":
                import qrcode
                qr = qrcode.QRCode(border=1)
                qr.add_data(info)
                qr.make(fit=True)
                png = self.data / "login_qr.png"
                png.parent.mkdir(parents=True, exist_ok=True)
                qr.make_image().save(str(png))
                try:
                    qr.print_ascii(invert=True)
                except Exception:
                    pass
                print(f"请用手机微信扫码登录。二维码图片：{png}")
            elif state == "WAITING_SCAN":
                print("等待扫码…")
            elif state == "SCANNED":
                print("已扫码，请在手机上确认。")
            elif state == "SUCCESS":
                print(f"登录成功：{info}")
                return 0
            elif state == "NO_ACCOUNT":
                print("后台提示找不到可登录的视频号。如果手机上要选择账号或还没确认，请完成；继续等待…")
            elif state in ("EXPIRED", "CANCELLED"):
                print("二维码已过期或已取消，请重新执行 login。")
                return 1
            elif state == "TIMEOUT":
                print("等待超过 5 分钟，请重新执行 login。")
                return 1
            else:
                print(f"未知状态：{state} {info}")
        return 1

    def _draft(self) -> dict[str, int]:
        return service.draft(self.store, self.cfg, self.completer())

    def _sync(self) -> dict[str, Any]:
        """全量同步一次，并记下哪些作品的评论没拉到（它们下面的回复这一轮不发）。"""
        r = service.sync(self.client(), self.store, self.cfg, force=True)
        self._hold = list(r["failed"])
        if r["failed"]:
            print(f"有 {len(r['failed'])} 个作品的评论没拉到（{r['error']}），这些作品下的回复这次不发。")
        return r

    def cmd_sync(self) -> int:
        r = self._sync()
        print(f"检查 {r['posts']} 个作品，新评论 {r['new']} 条："
              f"待回复 {r['pending']}、忽略 {r['skipped']}、需人工 {r['flagged']}、线索 {r['leads']}")
        d = self._draft()
        print(f"拟稿：待确认 {d['drafted']}、已排程 {d['scheduled']}、转人工 {d['flagged']}、失败 {d['errors']}")
        return 0

    def cmd_redraft(self) -> int:
        """把待确认（或指定）的评论退回重新拟稿，例如换了 AI 或改了语气之后。"""
        rows = self.store.by_status("drafted") if not self.args.ids else \
            self.pick(self.args.ids, ("drafted", "flagged", "failed"))
        rows = [r for r in rows if self.store.transition(r["comment_id"], ("drafted", "flagged", "failed"),
                                                         "pending", draft="", reason="", send_after=None)]
        d = self._draft()
        print(f"重新拟稿 {len(rows)} 条：待确认 {d['drafted']}、已排程 {d['scheduled']}、"
              f"转人工 {d['flagged']}、失败 {d['errors']}")
        return 0

    def cmd_list(self) -> int:
        statuses = (self.args.status,) if self.args.status else ("drafted", "flagged", "approved")
        for s in statuses:
            rows = self.store.by_status(s)
            print(f"== {STATUS_LABEL[s]}（{len(rows)}）==")
            self.show(rows)
        return 0

    def cmd_approve(self) -> int:
        rows = self.store.by_status("drafted") if self.args.all else self.pick(self.args.ids, ("drafted",))
        done = sum(1 for r in rows if r["draft"].strip() and
                   self.store.transition(r["comment_id"], ("drafted",), "approved", send_after=None))
        print(f"已批准 {done} 条。" + (f"（{len(rows) - done} 条回复是空的，没有批准）" if done < len(rows) else ""))
        return 0

    def cmd_skip(self) -> int:
        rows = self.pick(self.args.ids, ("drafted", "flagged", "approved", "pending", "failed"))
        done = sum(1 for r in rows if self.store.transition(
            r["comment_id"], service.NOT_SENT, "skipped", reason="手动忽略", send_after=None))
        print(f"已忽略 {done} 条。")
        return 0

    def cmd_edit(self) -> int:
        text = self.args.text.strip()
        if not text:
            print("回复内容不能是空的。")
            return 1
        allowed = ("drafted", "flagged", "approved", "failed")
        rows = self.pick([self.args.id], allowed)
        done = sum(1 for r in rows if self.store.transition(
            r["comment_id"], allowed, "approved", draft=text, reason="", send_after=None,
            edited=int(text != r["ai_draft"])))
        print(f"已改写并批准 {done} 条。")
        return 0 if done else 1

    def cmd_send(self) -> int:
        lock = acquire_lock(self.lock_path)
        try:
            self._park()
            # 发之前先看一眼微信那边：这段时间可能已经在手机上回过某些评论了
            r = self._sync()
            if r["closed"]:
                print(f"核对后有 {r['closed']} 条不用再发（已经回复过）。")
            return self._send()
        finally:
            lock.close()

    def _park(self) -> None:
        parked = service.park_interrupted(self.store)
        if parked:
            print(f"上次有 {parked} 条回复发到一半就中断了，已转为「发送失败」，同步核对后再决定是否重发。")

    def _send(self) -> int:
        waiting = len(self.store.by_status("approved"))
        due = len(self.store.due(int(time.time())))
        if not due:
            print("没有待发送的回复。" + (f"（还有 {waiting} 条没到发送时间）" if waiting else ""))
            return 0
        limits = self.cfg["limits"]
        print(f"待发送 {due} 条，每条间隔 {limits['min_delay_sec']}–{limits['max_delay_sec']} 秒。")
        sleep = (lambda s: None) if self.demo else time.sleep
        r = service.send(self.client(), self.store, self.cfg, sleep=sleep,
                         max_count=getattr(self.args, "max", None), hold_posts=self._hold)
        print(f"已发送 {r['sent']} 条，失败 {r['failed']} 条"
              + (f"，{r['refused']} 条因为已经有回复没发（转人工）" if r["refused"] else "") + "。"
              + (f" 停止原因：{r['stopped']}" if r["stopped"] else ""))
        return 0

    def cmd_run(self) -> int:
        seconds = max(10, int(self.cfg["run"]["interval_seconds"]))
        print(f"常驻模式：每 {seconds} 秒检查一次，模式 {self.cfg['reply']['mode']}。Ctrl+C 停止。")
        lock = acquire_lock(self.lock_path)
        try:
            self._park()
            while True:
                print(time.strftime("--- %Y-%m-%d %H:%M:%S ---"))
                try:
                    self.cmd_sync()
                    self._send()
                except AuthExpired:
                    raise
                except ChannelsError as e:      # 网络一时不通：这一轮算了，下一轮再来
                    print(f"这一轮没做完：{e}。{seconds} 秒后再试。")
                time.sleep(seconds)
        finally:
            lock.close()

    def cmd_gate_passwd(self) -> int:
        """设旧版单账号的访问密码（data/web_password.json，只存哈希）。多账号平台用平台用户登录，不用它。"""
        import getpass
        first = getpass.getpass("新的访问密码（至少 10 位）：")
        if len(first) < 10:
            print("密码太短，至少 10 位。")
            return 1
        if getpass.getpass("再输一遍：") != first:
            print("两次输入不一样，没有保存。")
            return 1
        path = self.root / self.file_cfg["web"]["password_file"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(hash_password(first)), encoding="utf-8")
        print(f"访问密码已保存（只存了哈希）：{path}")
        return 0

    def cmd_passwd(self) -> int:
        """sph-reply passwd <用户名>：重设平台用户的密码（隐藏输入两次），这个人各处的登录都失效。
        不给用户名是旧的单账号访问密码（同 gate-passwd，保留兼容）。"""
        import getpass
        if not self.args.username:
            print("（没给用户名：设的是旧版单账号的访问密码。重设平台用户的密码请用 sph-reply passwd <用户名>）")
            return self.cmd_gate_passwd()
        storage = open_storage(self.file_cfg, self.root)
        try:
            user = storage.find_user(self.args.username)
            if user is None:
                print(f"找不到这个用户：{self.args.username}")
                return 1
            first = getpass.getpass(f"{user['username']} 的新密码（至少 {MIN_PASSWORD} 位）：")
            if getpass.getpass("再输一遍：") != first:
                print("两次输入不一样，没有修改。")
                return 1
            problem = password_problem(first, user["username"])
            if problem:
                print(f"没有修改：{problem}")
                return 1
            storage.update_user(user["id"], password_hash=json.dumps(hash_password(first)),
                                password_changed_at=int(time.time()))
            # 注意：这是另一个进程改库；正在运行的服务有 5 秒的鉴权缓存，最多 5 秒内仍认旧会话
            storage.delete_user_sessions(user["id"])
        finally:
            storage.close()
        print(f"已重设 {user['username']} 的密码（只存了哈希），这个用户在各处的登录都已失效。")
        return 0

    def cmd_adduser(self) -> int:
        """新增平台用户（不需要邀请码），--admin 是管理员。密码隐藏输入两次，只存哈希。"""
        import getpass
        if self.demo:
            print("演示模式的用户每次启动都会重建，不需要新增。")
            return 1
        storage = open_storage(self.file_cfg, self.root)
        try:
            if storage.find_user(self.args.username) is not None:
                print("用户名已存在。")
                return 1
            first = getpass.getpass(f"密码（至少 {MIN_PASSWORD} 位）：")
            if getpass.getpass("再输一遍：") != first:
                print("两次输入不一样，没有建立。")
                return 1
            try:
                user = UserService(storage).add_user(self.args.username, first,
                                                     role="admin" if self.args.admin else "member")
            except AuthError as e:
                print(f"没有建立：{e}")
                return 1
        finally:
            storage.close()
        print(f"已建立{'管理员' if user['role'] == 'admin' else '用户'}：{user['username']}")
        return 0

    def cmd_migrate(self) -> int:
        """sph-reply migrate --from <旧 SQLite> --owner <用户名> [--session <session.json>]：
        把旧单账号数据搬进多账号数据库（归这个用户）。旧文件只读；不搬 cookie；可重复执行。"""
        from .migrate import MigrateError, migrate, summary_lines
        old = Path(self.args.from_file)
        old = old if old.is_absolute() else Path.cwd() / old
        session = Path(self.args.session) if self.args.session else old.with_name("session.json")
        storage = open_storage(self.file_cfg, self.root)
        try:
            try:
                added = migrate(storage, old, self.args.owner, session, now=int(time.time()))
            except MigrateError as e:
                print(e)
                return 1
            except StorageError as e:           # 例如这个平台账号已属于别的用户
                print(f"没有迁移：{e}")
                return 1
        finally:
            storage.close()
        print(f"迁移完成（归用户 {self.args.owner}，账号状态为需要重新扫码登录；cookie 没有搬）：")
        for line in summary_lines(added):
            print(line)
        print("（重复执行不会重复插入；上面是这一次新增的笔数。）")
        return 0

    def cmd_platform_probe(self) -> int:
        """sph-reply platform-probe <平台>：本机用真号扫码，只读地采集作品／评论列表的真实响应，去敏后存成测试样本。
        浏览器用自己的资料夹根 data/probe-browser，不和运行中的服务抢锁。详见 platforms/probe.py。"""
        from .platforms.probe import run_probe
        if self.demo:
            print("演示模式不连平台，不能采样。")
            return 1
        return run_probe(self.root, self.file_cfg, self.args.platform, out=self.args.out, headed=self.args.headed,
                         reuse=self.args.reuse, timeout=self.args.timeout)

    def cmd_status(self) -> int:
        counts = self.store.counts()
        for s, label in STATUS_LABEL.items():
            print(f"  {label}：{counts.get(s, 0)}")
        return 0

    def cmd_export(self) -> int:
        out = Path(self.args.out) if self.args.out else \
            self.data / time.strftime("comments_%Y%m%d_%H%M%S.csv")
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", newline="", encoding="utf-8-sig") as f:
            write_csv(f, self.store.all())
        print(f"已导出：{out}")
        return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sph-reply", description="CraneTalk 多平台评论助手")
    p.add_argument("--dir", default=".", help="项目文件夹（放 config.toml 与 data/）")
    p.add_argument("--demo", action="store_true", help="演示模式：用假数据，不连微信")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("web", help="打开网页平台（多账号，平台用户登录）")
    s.add_argument("--port", type=int, default=None)
    s.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    s.add_argument("--paused", action="store_true", help="启动时先暂停所有账号的自动发送")
    s = sub.add_parser("adduser", help="新增平台用户（不需要邀请码）")
    s.add_argument("username")
    s.add_argument("--admin", action="store_true", help="设为管理员")
    s = sub.add_parser("passwd", help="重设平台用户的密码")
    s.add_argument("username", nargs="?", help="用户名（不给：设旧版单账号的访问密码，同 gate-passwd）")
    s = sub.add_parser("migrate", help="把旧单账号数据（comments.db）迁进多账号数据库")
    s.add_argument("--from", dest="from_file", required=True, help="旧的 SQLite 文件（只读）")
    s.add_argument("--owner", required=True, help="归哪个平台用户（要先用 adduser 建立）")
    s.add_argument("--session", default=None, help="旧的 session.json（只读账号 ID 和昵称；默认取旧文件旁边的）")
    sub.add_parser("gate-passwd", help="设旧版单账号网页的访问密码")
    sub.add_parser("login", help="扫码登录（旧版单账号）")
    sub.add_parser("sync", help="拉新评论并拟回复")
    s = sub.add_parser("list", help="列出评论")
    s.add_argument("--status", choices=list(STATUS_LABEL))
    s = sub.add_parser("approve", help="批准回复")
    s.add_argument("ids", nargs="*")
    s.add_argument("--all", action="store_true")
    s = sub.add_parser("redraft", help="重新拟稿（不给编号则重拟全部待确认）")
    s.add_argument("ids", nargs="*")
    s = sub.add_parser("skip", help="忽略评论")
    s.add_argument("ids", nargs="+")
    s = sub.add_parser("edit", help="改写回复并批准")
    s.add_argument("id")
    s.add_argument("text")
    s = sub.add_parser("send", help="发送已到时间的回复")
    s.add_argument("--max", type=int, default=None, help="这次最多发几条")
    sub.add_parser("run", help="常驻：定时同步并发送（不带网页）")
    sub.add_parser("status", help="各状态数量")
    s = sub.add_parser("export", help="导出 CSV")
    s.add_argument("--out")
    s = sub.add_parser("platform-probe", help="本机用真号扫码，只读采样作品和评论的响应（去敏后存成测试样本）")
    s.add_argument("platform", choices=["douyin", "kuaishou", "xiaohongshu"])
    s.add_argument("--out", default="tests/fixtures/platforms", help="样本放哪个文件夹（默认 tests/fixtures/platforms）")
    s.add_argument("--headed", action="store_true", help="开浏览器窗口（默认无头），平台要滑块时可以自己操作")
    s.add_argument("--reuse", action="store_true", help="不扫码，用上次保存的会话（data/probe/<平台>.session）重新采样")
    s.add_argument("--timeout", type=int, default=600, help="扫码最多等几秒（默认 600）")
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    app = App(args)
    command = getattr(app, "cmd_" + args.cmd.replace("-", "_"))
    try:
        if args.cmd in LOCKED_COMMANDS:
            # 会改动评论状态的命令：网页平台在运行时不许从命令行同时改，免得互相打架
            lock = acquire_lock(app.lock_path)
            try:
                return command()
            finally:
                lock.close()
        return command()
    except AlreadyRunning:
        print("评论助手正在运行（网页平台或另一个窗口）。请在网页里操作，或者先把它关掉。")
        return 1
    except SetupError as e:
        print(e)
        return 1
    except DatabaseError as e:
        print(f"数据库出错：{e}")
        return 1
    except AuthExpired as e:
        print(f"登录问题：{e}\n请执行：sph-reply login")
        return 2
    except ChannelsError as e:
        print(f"后台错误：{e}")
        return 1
    except BrowserError as e:
        print(f"浏览器出错：{e}")
        return 1
    except LoginError as e:
        print(f"扫码登录没有成功：{e}")
        return 1
    except KeyboardInterrupt:
        print("\n已停止。")
        return 0


if __name__ == "__main__":
    sys.exit(main())
