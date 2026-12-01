"""平台接口客户端（标准库 urllib，不走系统代理）。"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

TIMEOUT = 20
MATERIAL_UPLOAD_TIMEOUT = 120         # 素材最多约 11 MB（base64 后），慢的上行 20 秒传不完
CAPS = ("material",)                 # 领任务时声明能做的事；旧平台不认这个体，照常回任务


class PlatformError(Exception):
    """平台连不上或返回了错误。status 是 HTTP 状态码（连不上时为 0）。"""

    def __init__(self, message: str = "", status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class Unauthorized(PlatformError):
    """令牌失效（401）：小助手需要重新配对。"""


def _no_proxy_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


class PlatformClient:
    def __init__(self, server: str, token: str | None, *, opener: Any = None) -> None:
        self.server = server.rstrip("/")
        self._token = token
        self.opener = opener if opener is not None else _no_proxy_opener()

    def _post(self, path: str, body: dict[str, Any], timeout: float = TIMEOUT) -> dict[str, Any]:
        headers = {"Content-Type": "application/json; charset=utf-8", "Accept": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        req = urllib.request.Request(self.server + path, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                     headers=headers, method="POST")
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            message = ""
            try:
                message = str(json.loads(exc.read().decode("utf-8", errors="replace")).get("error") or "")
            except (ValueError, AttributeError, OSError):
                pass
            if exc.code == 401:
                raise Unauthorized(message or "小助手需要重新配对", 401) from None
            raise PlatformError(message or f"平台返回了错误（{exc.code}）", exc.code) from None
        except (OSError, ValueError) as exc:          # URLError、超时、连接被拒
            raise PlatformError(f"连不上平台：{exc}") from None
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            raise PlatformError("平台返回的内容看不懂") from None
        return data if isinstance(data, dict) else {}

    def pair(self, code: str, device_name: str, version: str) -> dict[str, Any]:
        return self._post("/api/helper/pair", {"code": code, "device_name": device_name, "version": version})

    def heartbeat(self, info: dict[str, Any]) -> dict[str, Any]:
        return self._post("/api/helper/heartbeat", info)

    def next(self) -> dict[str, Any]:
        return self._post("/api/helper/next", {"caps": list(CAPS)})

    def report_scan(self, **kw: Any) -> dict[str, Any]:
        return self._post("/api/helper/scan", kw)

    def report_comment(self, comment_id: int, outcome: str, detail: str = "") -> dict[str, Any]:
        return self._post("/api/helper/comment", {"comment_id": comment_id, "outcome": outcome, "detail": detail})

    def report_search(self, search_id: str, accounts: list[dict[str, Any]], error: str = "") -> dict[str, Any]:
        return self._post("/api/helper/search", {"search_id": search_id, "accounts": accounts, "error": error})

    def report_material(self, **body: Any) -> dict[str, Any]:
        """上报素材（MaterialBody）。409（已超时退回）、404（视频不归这台小助手）由调用方按 4xx 处理，不重试。"""
        return self._post("/api/helper/material", body, timeout=MATERIAL_UPLOAD_TIMEOUT)
