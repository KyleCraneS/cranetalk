"""假的后台客户端：不连微信，用来试用界面和跑测试。"""
from __future__ import annotations

import time
from typing import Any

# 演示模式下，每次同步冒出一条新评论
DRIP_POOL = [
    ("export_A", "阿美", "哈哈哈太真实了"),
    ("export_B", "路人甲", "更新太慢了，催更"),
    ("export_A", "老周", "这个多少钱可以开始呀"),
    ("export_B", "Lily", "学到了，感谢分享"),
    ("export_A", "陈先生", "想了解合作，电话 13800138000"),
    ("export_B", "匿名用户", "讲得不对，我要投诉"),
    ("export_A", "小鱼", "第一次刷到，关注了"),
    ("export_B", "大刘", "背景音乐是什么歌"),
]


# 演示模式的历史数据：让总览页一打开就有两周的趋势可看
_NAMES = ["小王", "阿美", "老周", "Lily", "陈先生", "小鱼", "大刘", "路人甲", "晴天", "阿杰", "木子", "北风",
          "糖糖", "老张", "Kiki", "海盐", "南瓜", "七月", "阿布", "青柠"]
_PRAISE = [
    ("讲得很清楚，学到了", "谢谢认可，能帮上忙就好 😊"),
    ("终于有人把定投讲明白了", "哈哈谢谢，后面还会讲得更细一点"),
    ("收藏了，慢慢看", "好嘞，看完有想法随时来聊"),
    ("第二个坑我踩过，太真实了", "踩过才记得牢，现在知道就不晚"),
    ("每期都看，继续更新", "收到，这周还有一期，记得来"),
    ("比我看过的都好懂", "这句夸奖我收下啦，谢谢你"),
    ("原来是这样，之前一直理解错了", "搞明白就好，很多人一开始都这样"),
    ("支持，已关注", "谢谢关注，不会让你白关注的"),
    ("说得太对了", "哈哈英雄所见略同"),
    ("期待下一期", "已经在准备了，很快就来"),
]
_QUESTIONS = ["定投多久比较合适", "这个适合学生吗", "背景音乐是什么歌", "视频里的表格能分享吗", "亏了要不要继续投"]
_LEADS = ["这个多少钱可以开始", "怎么买，有链接吗", "想了解合作，电话 13900001234", "有没有课程，价格多少",
          "怎么联系你们"]
_SHORT = ["[强][强]", "666", "👍", "哈哈"]
_ANGRY = ["讲得不对，我要投诉", "这不就是骗人的吗"]
_HOUR_WEIGHTS = [1, 1, 0, 0, 0, 0, 1, 2, 3, 3, 3, 4, 7, 6, 3, 3, 3, 4, 5, 6, 8, 8, 6, 3]
_INTENT = ["怎么买", "多少钱", "价格", "怎么联系", "合作"]


def seed_history(store: Any, now: int, days: int = 13) -> int:
    """给空的演示库灌入过去两周的评论和回复。已经有评论时什么都不做，返回灌入的条数。"""
    import random

    from . import filters

    if store.all():
        return 0
    rng = random.Random(7)
    today = now - (now % 86400)             # 只用来排日期，差几个小时无所谓
    posts = [("export_A", "三分钟看懂基金定投", 3, (12840, 356, 88, 41)),
             ("export_B", "新手理财常见的五个坑", 25, (5230, 97, 30, 12)),
             ("export_C", "没人评论的视频", 1, (64, 2, 0, 0))]
    for export_id, title, age, (reads, likes, favs, forwards) in posts:
        store.upsert_post(export_id, title=title, cover_url="", create_time=now - age * 86400, comment_count=0,
                          read_count=reads, like_count=likes, fav_count=favs, forward_count=forwards, now=now)
    count = 0
    for back in range(days, 0, -1):
        for i in range(rng.randint(6, 15)):
            hour = rng.choices(range(24), weights=_HOUR_WEIGHTS)[0]
            created = min(today - back * 86400 + hour * 3600 + rng.randint(0, 3599), now - 3600)
            export_id, title = ("export_A", posts[0][1]) if rng.random() < 0.7 else ("export_B", posts[1][1])
            nick = rng.choice(_NAMES)
            roll = rng.random()
            status, reason, draft, sent_at, sent_by, edited = "sent", "", "", None, "", 0
            if roll < 0.66:
                content, draft = rng.choice(_PRAISE)
                manual = rng.random() < 0.15
                sent_by, edited = ("manual", 1) if manual else ("auto", 0)
                sent_at = min(created + (rng.randint(1800, 14400) if manual else rng.randint(600, 900)), now - 60)
            elif roll < 0.76:
                content, status, reason = rng.choice(_QUESTIONS), "flagged", "AI 判断需要人工处理"
            elif roll < 0.86:
                content = rng.choice(_LEADS)
                if "电话" in content:
                    status, reason = "flagged", "留了联系方式，建议人工跟进"
                else:
                    draft, sent_by, edited = "具体的我私下整理一份发主页置顶，你留意一下", "manual", 1
                    sent_at = min(created + rng.randint(1800, 9000), now - 60)
            elif roll < 0.96:
                content, status, reason = rng.choice(_SHORT), "skipped", "内容太短或只有表情"
            else:
                content, status, reason = rng.choice(_ANGRY), "flagged", "命中关键词：" + ("投诉" if "投诉" in rng.choice(_ANGRY) else "骗")
            cid = f"h{back:02d}{i:02d}"
            replies = [{"id": "r" + cid, "nickname": DemoClient.nickname, "avatar": "", "content": draft,
                        "created_at": sent_at, "is_self": True}] if sent_at else []
            store.add(comment_id=cid, export_id=export_id, video_title=title, nickname=nick, content=content,
                      created_at=created, status=status, reason=reason, raw={"commentId": cid}, seen_at=created + 60,
                      replies=replies, lead=filters.detect_lead(content, _INTENT))
            if status == "sent":
                store.set_status(cid, "sent", draft=draft, ai_draft="" if edited else draft, edited=edited,
                                 sent_at=sent_at, sent_by=sent_by)
            count += 1
    return count


class DemoClient:
    nickname = "演示账号"
    finder_username = "v2_demo@finder"

    def __init__(self, now: int | None = None, drip: bool = False) -> None:
        now = int(now if now is not None else time.time())
        self.sent: list[tuple[str, str, str]] = []      # (export_id, comment_id, content)
        self.drip = drip
        self._dripped = 0
        self.posts: list[dict[str, Any]] = [
            {"exportId": "export_A", "commentCount": 5, "createTime": now - 3 * 86400,
             "desc": {"description": "三分钟看懂基金定投"}},
            {"exportId": "export_B", "commentCount": 1, "createTime": now - 25 * 86400,
             "desc": {"description": "新手理财常见的五个坑"}},
            {"exportId": "export_C", "commentCount": 0, "createTime": now - 86400,
             "desc": {"description": "没人评论的视频"}},
        ]
        if drip:    # 界面演示用的作品数据
            for post, (reads, likes, favs, forwards) in zip(
                    self.posts, [(12840, 356, 88, 41), (5230, 97, 30, 12), (64, 2, 0, 0)]):
                post.update(readCount=reads, likeCount=likes, favCount=favs, forwardCount=forwards)
        self.comments: dict[str, list[dict[str, Any]]] = {
            "export_A": [
                self._c("1001", "小王", "讲得很清楚，定投多久比较合适？", now - 600),
                self._c("1002", "阿美", "[强][强]", now - 500),
                self._c("1003", "老李", "这个多少钱可以开始？", now - 400),
                self._c("1004", self.nickname, "欢迎大家留言讨论", now - 300),
                self._c("1005", "小陈", "之前看过你另一个视频，受益匪浅", now - 200,
                        replies=[self._c("2001", self.nickname, "谢谢支持", now - 100)]),
            ],
            "export_B": [
                self._c("1006", "路人甲", "第三个坑我真的踩过哈哈", now - 20 * 86400),
            ],
            "export_C": [],
        }

    def _c(self, cid: str, nick: str, content: str, ts: int,
           replies: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        username = self.finder_username if nick == self.nickname else f"v2_{nick}@finder"
        return {"commentId": cid, "commentNickname": nick, "username": username, "commentContent": content,
                "commentCreatetime": str(ts), "commentHeadurl": "", "commentLikeCount": 0,
                "levelTwoComment": replies or []}

    def _post(self, export_id: str) -> dict[str, Any]:
        return next(p for p in self.posts if p["exportId"] == export_id)

    def list_posts(self, page_size: int = 20) -> list[dict[str, Any]]:
        if self.drip and self._dripped < len(DRIP_POOL):
            export_id, nick, content = DRIP_POOL[self._dripped]
            self._dripped += 1
            self.comments[export_id].append(self._c(f"3{self._dripped:03d}", nick, content, int(time.time())))
            self._post(export_id)["commentCount"] += 1
        return self.posts[:page_size]

    def list_comments(self, export_id: str) -> list[dict[str, Any]]:
        return self.comments.get(export_id, [])

    def reply(self, export_id: str, comment: dict[str, Any], content: str) -> None:
        self.sent.append((export_id, comment["commentId"], content))
        for c in self.comments.get(export_id, []):
            if c["commentId"] == comment["commentId"]:
                c["levelTwoComment"] = c["levelTwoComment"] + [
                    self._c(f"r{len(self.sent)}", self.nickname, content, int(time.time()))]
                self._post(export_id)["commentCount"] += 1

    def check_login(self) -> None:
        pass

    def ping(self) -> None:
        pass


class DemoLoginDriver:
    """假的平台登录器（演示模式与测试用），符合 accounts.LoginDriver：不连任何平台。

    每 poll 一次前进一步：waiting → scanned →（verify 不是 None 时）verify_required → ok。
    uid / nickname / avatar 是「扫到」的号；verify 是 None 或 "sms"；
    code 是期望的验证码（None：填什么都算对）。step_seconds 让每一步慢一点，界面上看得到二维码。
    """

    def __init__(self, uid: str = DemoClient.finder_username, nickname: str = DemoClient.nickname,
                 avatar: str = "", verify: str | None = None, code: str | None = None,
                 step_seconds: float = 0.0) -> None:
        self.uid, self.nickname, self.avatar = uid, nickname, avatar
        self.verify = verify
        self.code = code
        self.step_seconds = step_seconds
        self.closed = False
        self._state = "idle"
        self._verified = False
        self._error = ""
        self._qr: bytes | None = None

    def start(self) -> None:
        from .engine import make_qr
        self._qr = make_qr(f"https://example.invalid/demo-login?uid={self.uid}")
        self._state = "waiting"

    def qr_png(self) -> bytes | None:
        return self._qr

    def poll(self) -> dict[str, Any]:
        if self.step_seconds:
            time.sleep(self.step_seconds)
        if self._state == "waiting":
            self._state = "scanned"
        elif self._state == "scanned":
            self._state = "verify_required" if self.verify and not self._verified else "ok"
        elif self._state == "verify_required" and self._verified:
            self._state = "ok"
        return {"state": self._state, "verify_kind": self.verify if self._state == "verify_required" else None,
                "error": self._error}

    def submit_verification(self, code: str | None = None) -> None:
        if not code:
            self._error = "请输入验证码"
        elif self.code is not None and code != self.code:
            self._error = "验证码不对，请重新输入"
        else:
            self._verified, self._error = True, ""

    def result(self) -> dict[str, Any]:
        return {"uid": self.uid, "nickname": self.nickname, "avatar": self.avatar,
                "session_state": {"demo": True, "finder_username": self.uid, "nickname": self.nickname}}

    def close(self) -> None:
        self.closed = True


def seed_meta(storage: Any, account_ids: list[int], admin_id: int, operator_id: int, now: int) -> None:
    """示范账号页要看得到的东西：两个分组（门店矩阵、品牌号）、一个号的备注、一个号的运营人。
    account_ids 依序是 [理财小课堂, 好物分享, 门店日常]；operator_id 是示范的成员（负责人以外的同事）。
    新平台（抖音、快手、小红书）的示范号先不加，等它们的客户端做好再说。"""
    brand = storage.create_group("品牌号", admin_id, now)
    stores = storage.create_group("门店矩阵", admin_id, now)
    if len(account_ids) >= 2:
        storage.set_accounts_group(account_ids[:2], brand)
    if len(account_ids) >= 3:
        storage.set_accounts_group(account_ids[2:3], stores)
        storage.set_account_meta(account_ids[2], remark="一号店")
    if account_ids:
        storage.add_operators(account_ids[:1], [operator_id])
