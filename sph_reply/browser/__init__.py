"""浏览器层：Chrome 109 + 原始 CDP。给抖音、快手、小红书的扫码登录和页面内请求用。"""
from .cdp import BrowserError, CdpConnection, CdpError
from .pool import BrowserBusy, BrowserPool, Page, find_chrome

__all__ = ["BrowserBusy", "BrowserError", "BrowserPool", "CdpConnection", "CdpError", "Page", "find_chrome"]
