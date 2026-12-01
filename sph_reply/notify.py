"""通知：把提醒发到企业微信、飞书、钉钉的群机器人，或任意接收 JSON 的地址。

通知地址是使用者自己在设置页填的，服务器会去连它。为了不被拿来探测服务器的内网（服务器管理面板、同机的别的项目、
云服务器的元数据地址），send_webhook 是唯一出口，而且：
- 只收 http / https（端口不限），网址里不能带用户名密码；
- 先解析域名，只要有任何一个地址是本机、内网、链路本地、CGNAT（100.64/10）、组播、保留、未指定、IPv6 ULA
  或其他非公网地址，就拒绝；
- 直接连解析出来、检查过的那个 IP（不再解析第二次：DNS 中途换成内网地址也骗不到），HTTPS 照样按域名验证书；
- 不跟随转址，连线 5 秒、读取 10 秒超时；
- 出错时的讯息只有几种固定说法，不带对方的网址、地址或底层错误。
"""
from __future__ import annotations

import ipaddress
import json
import socket
from typing import Any, Callable
from urllib.parse import urlparse

PRIVATE_URL = "通知地址不能指向内网或本机"
BAD_URL = "通知地址格式不对"
UNREACHABLE = "连不上通知地址"
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 10
_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_ULA = ipaddress.ip_network("fc00::/7")

Address = ipaddress.IPv4Address | ipaddress.IPv6Address


class WebhookError(Exception):
    """通知没发出去。讯息是固定的几种说法；status 是对方回的 HTTP 状态码（没有回应时为 None）。"""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def address_blocked(ip: Address) -> bool:
    """这个地址不许服务器去连：只放行公网地址。"""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped                 # ::ffff:127.0.0.1 也是本机
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip in _ULA:
        return True
    return (ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified or ip.is_multicast
            or ip.is_reserved or not ip.is_global)


def url_problem(url: Any) -> str:
    """不连网就看得出来的问题（设置页先挡一次）：格式不对、本机的名字、字面上的内网 IP。没问题返回空字符串。
    域名解析到哪里要到发送时才知道：那一步由 send_webhook 把关。"""
    if not isinstance(url, str):
        return BAD_URL
    try:
        parsed = urlparse(url.strip())
        parsed.port                         # 端口不是数字时这里会拋 ValueError
    except ValueError:
        return BAD_URL
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        return BAD_URL
    host = parsed.hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return PRIVATE_URL
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return ""
    return PRIVATE_URL if address_blocked(ip) else ""


def build_payload(url: str, text: str) -> dict[str, Any]:
    """按机器人类型组消息体。认不出类型时发 {"text": ...}。"""
    host = (urlparse(url).hostname or "").lower()
    if host.endswith("feishu.cn") or host.endswith("larksuite.com"):
        return {"msg_type": "text", "content": {"text": text}}
    if host.endswith("qyapi.weixin.qq.com") or host.endswith("dingtalk.com"):
        return {"msgtype": "text", "text": {"content": text}}
    return {"text": text}


def resolve(host: str, port: int) -> list[str]:
    """域名解析出来的所有地址。"""
    return [info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


def vetted_address(host: str, port: int, lookup: Callable[[str, int], list[str]] | None = None) -> str:
    """解析域名并检查每一个地址，全部是公网地址才返回第一个（之后就连它）。"""
    try:
        found = (lookup or resolve)(host, port)
    except (OSError, UnicodeError):
        raise WebhookError(UNREACHABLE) from None
    addresses: list[Address] = []
    for raw in found:
        try:
            addresses.append(ipaddress.ip_address(str(raw).split("%", 1)[0]))
        except ValueError:
            raise WebhookError(BAD_URL) from None
    if not addresses:
        raise WebhookError(UNREACHABLE)
    if any(address_blocked(ip) for ip in addresses):
        raise WebhookError(PRIVATE_URL)
    return str(addresses[0])


def post_to(ip: str, url: str, body: bytes) -> int:
    """连到已经检查过的 ip 发 POST（Host 头和 HTTPS 证书都按网址里的域名），不跟随转址。返回 HTTP 状态码。"""
    import certifi
    import urllib3

    parsed = urlparse(url)
    https = parsed.scheme == "https"
    port = parsed.port or (443 if https else 80)
    path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    timeout = urllib3.Timeout(connect=CONNECT_TIMEOUT, read=READ_TIMEOUT)
    if https:
        pool: Any = urllib3.HTTPSConnectionPool(
            ip, port, timeout=timeout, retries=False, cert_reqs="CERT_REQUIRED", ca_certs=certifi.where(),
            server_hostname=parsed.hostname, assert_hostname=parsed.hostname)
    else:
        pool = urllib3.HTTPConnectionPool(ip, port, timeout=timeout, retries=False)
    try:
        response = pool.urlopen("POST", path, body=body, redirect=False, retries=False,
                                headers={"Host": parsed.netloc, "Content-Type": "application/json; charset=utf-8",
                                         "User-Agent": "sph-reply-notify"})
        return int(response.status)
    except urllib3.exceptions.HTTPError:
        raise WebhookError(UNREACHABLE) from None
    finally:
        pool.close()


def send_webhook(url: str, text: str, post: Callable[..., Any] | None = None, *,
                 lookup: Callable[[str, int], list[str]] | None = None) -> None:
    """发一条通知。失败时拋 WebhookError（讯息不带网址和底层错误），由调用方记录。

    post 是给测试用的替身：给了就由它负责连线（网址的格式和字面地址照样先检查）。"""
    problem = url_problem(url)
    if problem:
        raise WebhookError(problem)
    url = url.strip()
    payload = build_payload(url, text)
    if post is not None:
        response = post(url, json=payload, timeout=READ_TIMEOUT)
        response.raise_for_status()
        return
    parsed = urlparse(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    ip = vetted_address(parsed.hostname or "", port, lookup)
    status = post_to(ip, url, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    if not 200 <= status < 300:
        raise WebhookError(f"通知地址返回 HTTP {status}", status)
