"""視頻號助手後台（channels.weixin.qq.com）客戶端。

介面路徑與參數參考 dsxksss/wx_video_sdk 的原始碼。這些是後台網頁自己用的內部介面，
沒有官方文件，微信改版時可能失效。
"""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator

import requests

BASE = "https://channels.weixin.qq.com/cgi-bin/mmfinderassistant-bin"
LOGIN_PAGE = "https://channels.weixin.qq.com/mobile/confirm_login.html?token="
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

AUTH_LOGIN_CODE = "/auth/auth_login_code"
AUTH_LOGIN_STATUS = "/auth/auth_login_status"
AUTH_DATA = "/auth/auth_data"
HELPER_UPLOAD_PARAMS = "/helper/helper_upload_params"
POST_LIST = "/post/post_list"
COMMENT_LIST = "/comment/comment_list"
CREATE_COMMENT = "/comment/create_comment"

AUTH_CODES = (300333, 300334)      # 后台表示「没登录」的错误码（300334 已在真账号上见过）

LOGIN_STATES = {
    (0, 0): "WAITING_SCAN",
    (5, 1): "SCANNED",
    (1, 1): "SUCCESS",
    (5, 2): "NO_ACCOUNT",
    (4, 0): "EXPIRED",
    (3, 0): "CANCELLED",
}


class ChannelsError(Exception):
    """後台回傳錯誤或網路失敗。"""

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class AuthExpired(ChannelsError):
    """登入失效，需要重新掃碼。"""


class BrowserBusyError(ChannelsError):
    """发送时拿不到这个号的浏览器（正被别的任务用，或同时启动的太多）：这条回复没发出去，也不算失败。
    引擎把它放回待发送、下一轮再发；不计入连续失败，不写失败原因。
    发送路径抛的带 code（明确没发）；读路径（同步、读回复数）抛的 code 为 None，引擎不会拿它去判登录失效。"""


class AlreadyReplied(ChannelsError):
    """读不到楼中楼的平台：这条评论发送前已经有回复，看不到是谁回的，所以不发、转人工。
    明确没发出去；这是评论本身的情况，不是发送出了问题，不计入连续失败。"""


class RepliesUnreadable(AlreadyReplied):
    """已经有回复、楼中楼又读不到（抖音回错误、没读全）：看不到号主回过没有，所以这次不发。
    自动发送一律到此为止；人工发送时，使用者到平台里看过、明确确认号主没回过，才带 person_checked 再发
    （service.send_manual 的 confirm_replied）。读得到而且号主回过的，抛的是 AlreadyReplied，确认了也不发。"""


class IncompleteReplies(ChannelsError):
    """读到了楼中楼，但这条评论自己的回复没读全（读到的比回复数少、页数太多）。
    和接口整个读不了不同：同步不拿它判断「接口坏了、别再读」，只当这一条读失败（service._ReplyReader）。
    replies 是读到的那一部分：里面有号主的回复，就已经能断定「号主回过」。"""

    def __init__(self, message: str, code: int | None = None,
                 replies: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message, code)
        self.replies = list(replies or [])


class RiskControl(ChannelsError):
    """平台要求滑块／短信等人机验证（抖音 verify_required、小红书 461／471、快手风控码）。

    引擎收到它：这个号写 attention、暂停自动发送、发通知，不自动重试。
    code 恒不为 None：回复没有发出去，service 当明确的失败，不当作「结果未确认」。"""


class NeedsManualCheck(ChannelsError):
    """回复请求发出了，但没法确认平台收没收到，而且这个平台读不到楼中楼、同步也核对不了：
    只能请人到平台里看。code 恒为 None（service 记「结果未确认」，needs_confirm 为真，不自动重发）。"""

    def __init__(self, message: str) -> None:
        super().__init__(message, code=None)


def repair_text(value: Any) -> Any:
    """把后台返回的数据里残缺的字符换成「�」。

    评论里偶尔会有半个 emoji（JSON 里只剩一半的代理对）。这种字符写不进数据库，
    不处理的话一条坏评论就能让整次同步失败。
    """
    if isinstance(value, str):
        try:
            value.encode("utf-8")
            return value
        except UnicodeEncodeError:
            return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    if isinstance(value, list):
        return [repair_text(v) for v in value]
    if isinstance(value, dict):
        return {repair_text(k): repair_text(v) for k, v in value.items()}
    return value


class ChannelsClient:
    def __init__(self, session_file: str | Path | None = None,
                 http: requests.Session | None = None) -> None:
        self.session_file = Path(session_file) if session_file else None
        self.http = http or requests.Session()
        self.uin = "0000000000"
        self.finder_username = ""
        self.nickname = ""
        self.token = ""

    # ---- 底層請求 ----

    def request(self, path: str, data: dict[str, Any] | None = None, *,
                as_json: bool = False, with_params: bool = False) -> Any:
        ts = str(int(time.time() * 1000))
        body: dict[str, Any] = {
            "timestamp": ts,
            "_log_finder_uin": "",
            "_log_finder_id": self.finder_username,
            "rawKeyBuff": None,
            "pluginSessionId": None,
            "scene": 7,
            "reqScene": 7,
        }
        body.update(data or {})
        headers = {"X-Wechat-Uin": self.uin, "User-Agent": USER_AGENT}
        params = None
        if with_params:
            params = {"token": self.token, "timestamp": ts, "_log_finder_uin": "",
                      "_log_finder_id": "", "scene": 7, "reqScene": 7}
        kwargs: dict[str, Any] = {"headers": headers, "params": params, "timeout": 30}
        if as_json:
            kwargs["json"] = body
        else:
            kwargs["data"] = body
        try:
            resp = self.http.post(BASE + path, **kwargs)
            resp.raise_for_status()
            payload = resp.json()
        except requests.RequestException as e:
            raise ChannelsError(f"网络错误 {path}：{e}") from e
        except ValueError as e:
            raise ChannelsError(f"{path} 返回的不是 JSON") from e

        if not isinstance(payload, dict):
            raise ChannelsError(f"{path} 返回的内容格式不对")
        code = payload.get("errCode")
        if code in AUTH_CODES:
            raise AuthExpired("登录已失效，请重新扫码", code=code)
        if code != 0:
            raise ChannelsError(f"{path} 返回错误 {code}：{payload.get('errMsg', '')}", code=code)
        data = repair_text(payload.get("data") or {})
        return data if isinstance(data, dict) else {}

    # ---- 登入 ----

    def login_steps(self, poll_interval: float = 2.0,
                    sleep: Callable[[float], None] = time.sleep,
                    max_wait: float = 300.0) -> Iterator[tuple[str, str]]:
        """掃碼登入。依序產生 (狀態, 後台原始回應 JSON)；第一個是 ("QR", 掃碼網址)。

        NO_ACCOUNT 不視為結束：實測號主掃碼也可能先回這個狀態（例如要在手機上選帳號），
        所以繼續輪詢，直到成功、過期、取消或超過 max_wait 秒。
        """
        data = self.request(AUTH_LOGIN_CODE)
        self.token = data.get("token") or ""
        if not self.token:
            raise ChannelsError("拿不到登录 token")
        yield "QR", LOGIN_PAGE + self.token

        last = ""
        waited = 0.0
        while True:
            data = self.request(AUTH_LOGIN_STATUS, {"token": self.token}, with_params=True)
            state = LOGIN_STATES.get((data.get("status"), data.get("acctStatus")),
                                     f"UNKNOWN_{data.get('status')}_{data.get('acctStatus')}")
            if state == "SUCCESS":
                self._load_account()
                self.save_session()
                yield "SUCCESS", self.nickname
                return
            if state != last:
                yield state, json.dumps(data, ensure_ascii=False)
                last = state
            if state in ("EXPIRED", "CANCELLED"):
                return
            if waited >= max_wait:
                yield "TIMEOUT", ""
                return
            sleep(poll_interval)
            waited += poll_interval

    def _load_account(self) -> None:
        data = self.request(AUTH_DATA)
        user = data.get("finderUser") or {}
        self.finder_username = user.get("finderUsername") or ""
        self.nickname = user.get("nickname") or ""
        if not self.finder_username:
            raise AuthExpired("后台没有返回账号数据，登录可能已失效")
        try:
            self.uin = str(self.request(HELPER_UPLOAD_PARAMS).get("uin") or self.uin)
        except ChannelsError:
            pass    # uin 只是請求標頭，拿不到不影響後續

    def save_session(self) -> None:
        if not self.session_file:
            return
        self.session_file.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps({
            "cookies": requests.utils.dict_from_cookiejar(self.http.cookies),
            "uin": self.uin,
            "finder_username": self.finder_username,
            "nickname": self.nickname,
            "saved_at": int(time.time()),
        }, ensure_ascii=False, indent=2)
        # 先写到临时文件再换名：写到一半断电，也不会留下半个文件
        tmp = self.session_file.with_name(self.session_file.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self.session_file)

    def load_session(self) -> bool:
        """讀回上次的登入狀態並向後台確認仍有效。無檔案或檔案損壞回傳 False，失效則丟 AuthExpired。"""
        if not self.session_file or not self.session_file.exists():
            return False
        try:
            saved = json.loads(self.session_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False        # 文件坏了（例如写到一半断电）：当作没登录，重新扫码即可
        if not isinstance(saved, dict) or not isinstance(saved.get("cookies") or {}, dict):
            return False
        self.http.cookies.update(saved.get("cookies") or {})
        self.uin = saved.get("uin") or self.uin
        self.finder_username = saved.get("finder_username") or ""
        self.nickname = saved.get("nickname") or ""
        self.check_login()
        return True

    def export_session(self) -> dict[str, Any]:
        """目前的登入狀態（可存進資料庫）。內含 cookie，呼叫端要加密後才能保存。"""
        return {
            "cookies": requests.utils.dict_from_cookiejar(self.http.cookies),
            "uin": self.uin,
            "finder_username": self.finder_username,
            "nickname": self.nickname,
        }

    def import_session(self, state: dict[str, Any]) -> None:
        """只設定狀態，不呼叫後台；要確認有效請接著 check_login()。"""
        cookies = state.get("cookies")
        if isinstance(cookies, dict):
            self.http.cookies.update(cookies)
        self.uin = state.get("uin") or self.uin
        self.finder_username = state.get("finder_username") or ""
        self.nickname = state.get("nickname") or ""

    def check_login(self) -> None:
        """确认登录仍有效。失效抛 AuthExpired，网络或其他后台错误抛 ChannelsError。"""
        self._load_account()

    def ping(self) -> None:
        """保活：发一个轻量请求。登录失效时抛 AuthExpired。"""
        self.request(AUTH_DATA)

    # ---- 作品與評論 ----

    # 注意：作品與評論介面一定要用 JSON 送出。用表單格式時布林值會變成字串 "False"，
    # 後台把它當成真，評論列表就只回「精選評論」（實測為 0 則）。

    def list_posts(self, page_size: int = 20) -> list[dict[str, Any]]:
        data = self.request(POST_LIST, {
            "pageSize": page_size, "currentPage": 1, "onlyUnread": False, "lastBuff": "",
            "userpageType": 3, "needAllCommentCount": True, "forMcn": False,
        }, as_json=True)
        posts = data.get("list")
        return posts if isinstance(posts, list) else []

    def list_comments(self, export_id: str, max_pages: int = 10) -> list[dict[str, Any]]:
        comments: list[dict[str, Any]] = []
        buff = ""
        for _ in range(max_pages):
            data = self.request(COMMENT_LIST, {
                "lastBuff": buff, "exportId": export_id, "commentSelection": False, "forMcn": False,
            }, as_json=True)
            page = data.get("comment")
            comments.extend(page if isinstance(page, list) else [])
            buff = data.get("lastBuff") or ""
            more = str(data.get("downContinueFlag", data.get("continueFlag", "0"))).lower()
            if more not in ("1", "true") or not buff:
                break
        return comments

    def reply(self, export_id: str, comment: dict[str, Any], content: str) -> None:
        self.request(CREATE_COMMENT, {
            "replyCommentId": comment["commentId"],
            "rootCommentId": comment["commentId"],
            "content": content,
            "clientId": str(uuid.uuid4()),
            "comment": comment,
            "exportId": export_id,
        }, as_json=True)
