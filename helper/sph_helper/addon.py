"""mitmproxy 插件：给视频号页面注入脚本，并在本地回答页面的命令通道请求。"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from mitmproxy import http

from .bridge import PageBridge
from .redact import note_line, probe_record, safe_url, shape_line

MARKER = "__SPH_TAP__"
CHANNELS_HOST = "channels.weixin.qq.com"
RES_HOST = "res.wx.qq.com"
JS_MARKER = "__SPH_JS__"
JS_TRIGGERS = ("finderGetCommentDetail",)
PATH_CMD = "/__sph_cmd__"
PATH_RES = "/__sph_res__"
PATH_PROBE = "/__sph_probe__"
_HEAD_RE = re.compile(r"<head(?:\s[^>]*)?>", re.IGNORECASE)
_HTML_RE = re.compile(r"<html(?:\s[^>]*)?>", re.IGNORECASE)
_DOCTYPE_RE = re.compile(r"<!doctype[^>]*>", re.IGNORECASE)
_NO_STORE = {"Cache-Control": "no-store"}
CONSOLE_MAX_LINES = 200                              # 页面报来的探查行最多打这么多（防刷屏）
_LEN_RE = re.compile(r'"(str|arr|obj):\d+"')         # 去重时不看长度：同一形状只打一次


def _json_response(payload: object) -> http.Response:
    return http.Response.make(
        200, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        {"Content-Type": "application/json; charset=utf-8", **_NO_STORE},
    )


def _body_text(req: http.Request) -> str:
    """页面发来的 JSON 一律按 UTF-8 解（请求头常没有 charset，默认会按 latin-1 解成乱码）。"""
    return (req.content or b"").decode("utf-8", errors="replace")


def _host(flow: http.HTTPFlow) -> str:
    return flow.request.pretty_host.lower()


def _is_channels(flow: http.HTTPFlow) -> bool:
    host = _host(flow)
    return host == CHANNELS_HOST or host.endswith("." + CHANNELS_HOST)


def _is_page_host(flow: http.HTTPFlow) -> bool:
    """页面源站可能是 channels 主机，也可能是脚本所在的 res.wx.qq.com。"""
    return _is_channels(flow) or _host(flow) == RES_HOST


class Injector:
    def __init__(self, bridge: PageBridge, script: str, probe_path: Path | None,
                 diag_path: Path | None = None) -> None:
        self.diag_path = diag_path
        self.bridge = bridge
        self.script = script
        self.probe_path = probe_path
        self._printed: set[str] = set()

    def request(self, flow: http.HTTPFlow) -> None:
        headers = flow.request.headers
        headers.pop("If-None-Match", None)
        headers.pop("If-Modified-Since", None)
        if not _is_page_host(flow):
            return
        path = flow.request.path.split("?", 1)[0]
        if path in (PATH_RES, PATH_PROBE):
            self._diag(f"local {flow.request.method} {_host(flow)} {path}")
        if path == PATH_CMD:
            # 页面报上本窗口能做什么，例如 ?can=comment,blogger；bridge 据此挑这个窗口能做的命令
            can = {c for c in (flow.request.query.get("can") or "").split(",") if c}
            flow.response = _json_response(self.bridge.poll(can))
        elif path == PATH_RES:
            flow.response = http.Response.make(204, b"", _NO_STORE)  # 先本地应答，绝不转发出去
            try:
                self.bridge.deliver(json.loads(_body_text(flow.request) or "null"))
            except Exception:
                pass
        elif path == PATH_PROBE:
            flow.response = http.Response.make(204, b"", _NO_STORE)
            try:
                self._record_probe(_body_text(flow.request))
            except Exception:  # 含 RecursionError：记录失败就丢弃
                pass

    def _record_probe(self, body: str) -> None:
        data = json.loads(body)
        kind = data.get("kind") if isinstance(data, dict) else None
        if kind == "hello" and isinstance(data.get("data"), dict):
            self.bridge.note_page(data["data"])
        elif kind == "shape":           # 探查：页面自己的评论类请求/返回的结构（run 和 probe 都打到控制台）
            self._console(shape_line(data.get("data")))
        elif kind == "note":
            self._console(note_line(data.get("data")))
        if self.probe_path is None:
            return
        line = json.dumps({"t": time.strftime("%Y-%m-%d %H:%M:%S"), "data": probe_record(data)},
                          ensure_ascii=False)
        with self.probe_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def _console(self, line: str | None) -> None:
        """把页面报来的一行打到小助手控制台：几个窗口报同一形状只打一次，最多打 CONSOLE_MAX_LINES 行。
        行里只有结构（shape_line / note_line 已经把取值换掉）。"""
        if not line:
            return
        key = _LEN_RE.sub(r'"\1"', line)
        if key in self._printed or len(self._printed) >= CONSOLE_MAX_LINES:
            return
        self._printed.add(key)
        print(line, flush=True)

    def _diag(self, line: str) -> None:
        """诊断日志：只写结构信息，任何失败都不能影响流量。"""
        if self.diag_path is None:
            return
        try:
            with self.diag_path.open("a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%H:%M:%S')} {line}\n")
        except Exception:
            pass

    def _tls_failed(self, side: str, data: object) -> None:
        try:
            conn = getattr(data, "conn", None)
            host = getattr(conn, "sni", None) or getattr(conn, "address", None)
            self._diag(f"tls_failed {side} host={host} error={getattr(conn, 'error', None)}")
        except Exception:
            pass

    def tls_failed_client(self, data) -> None:  # noqa: ANN001
        self._tls_failed("client", data)

    def tls_failed_server(self, data) -> None:  # noqa: ANN001
        self._tls_failed("server", data)

    def response(self, flow: http.HTTPFlow) -> None:
        injected = "no"
        n = len(flow.response.content or b"") if flow.response is not None else 0  # 注入前的长度
        try:
            injected = self._inject(flow)
        finally:
            try:
                resp = flow.response
                is_poll = flow.request.path.split("?", 1)[0] == PATH_CMD
                if resp is not None and self.diag_path is not None and not is_poll:
                    ct = resp.headers.get("content-type", "")
                    self._diag(f"resp {flow.request.method} {_host(flow)} {safe_url(flow.request.path)} "
                               f"{resp.status_code} ct={ct} len={n} inj={injected}")
            except Exception:
                pass

    def _inject(self, flow: http.HTTPFlow) -> str:
        resp = flow.response
        if resp is None:
            return "no"
        ctype = resp.headers.get("content-type", "").lower()
        if _is_channels(flow) and "text/html" in ctype:
            return "html" if self._inject_html(resp) else "no"
        if _is_page_host(flow) and ("javascript" in ctype or flow.request.path.split("?", 1)[0].endswith(".js")):
            return "js" if self._inject_js(resp) else "no"
        return "no"

    def _inject_js(self, resp: http.Response) -> bool:
        raw = resp.content  # 已按 content-encoding 解开
        if not raw:
            return False
        try:
            text = raw.decode("utf-8")  # 严格按 UTF-8；解不开就原样放行
        except UnicodeDecodeError:
            return False
        if JS_MARKER in text or not any(t in text for t in JS_TRIGGERS):
            return False
        # typeof window 检查：Worker / ServiceWorker 里没有 window，直接跳过注入，包本身照常运行
        guard = (f';/*{JS_MARKER}*/(function(){{if(typeof window==="undefined"||window.{MARKER})return;'
                 f"window.{MARKER}=1;{self.script}\n}})();\n")
        resp.content = guard.encode("utf-8") + raw  # 不改 content-type
        return True

    def _inject_html(self, resp: http.Response) -> bool:
        text = resp.get_text(strict=False)
        if not text or MARKER in text:
            return False
        tag = f"<script>/*{MARKER}*/{self.script}</script>"
        m = _HEAD_RE.search(text) or _HTML_RE.search(text) or _DOCTYPE_RE.match(text.lstrip())
        if m and m.re is _DOCTYPE_RE:
            end = len(text) - len(text.lstrip()) + m.end()
        else:
            end = m.end() if m else 0
        resp.set_text(text[:end] + tag + text[end:])
        for h in ("content-security-policy", "content-security-policy-report-only"):
            # 内联脚本会被 CSP 拦掉，所以去掉页面自带的 CSP 头
            resp.headers.pop(h, None)
        return True
