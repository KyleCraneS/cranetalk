"""命令行：python -m sph_helper check | probe | pair <平台地址> <配对码> | run"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import settings, wechat
from .paths import data_dir
from .version import package_version

SCRIPT_PATH = Path(__file__).with_name("inject.js")
CA_CERT = Path.home() / ".mitmproxy" / "mitmproxy-ca-cert.cer"
# 只解密视频号页面所在的两个主机（注入脚本和 /__sph_cmd__ 等本地路径都在这两个主机下），其余流量原样放行。
# mitmproxy 拿「主机:端口」做 re.search，所以两头都要锚定。
ALLOW_HOSTS = (r"^channels\.weixin\.qq\.com(:\d+)?$", r"^res\.wx\.qq\.com(:\d+)?$")


ENABLE_QUICK_EDIT_MODE = 0x0040
ENABLE_EXTENDED_FLAGS = 0x0080


def _disable_quick_edit(k32=None) -> bool:
    """关掉本窗口的「快速编辑」：开着时在窗口里点一下就进入选择状态，程序往窗口打印会被卡住，
    代理跟着停，视频号连网址都查不到（真机遇到）。只改这个控制台窗口，不动系统设置。"""
    try:
        if k32 is None:
            if sys.platform != "win32":
                return False
            k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = k32.GetStdHandle(-10)                     # 标准输入
        mode = ctypes.c_ulong(0)
        if not k32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False                                    # 没有控制台（被重定向等）就不管
        return bool(k32.SetConsoleMode(handle, (mode.value | ENABLE_EXTENDED_FLAGS) & ~ENABLE_QUICK_EDIT_MODE))
    except Exception:
        return False


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined]
    except Exception:
        return False


def cert_trusted() -> bool:
    """只读查询系统证书库，不做任何修改。"""
    try:
        r = subprocess.run(["certutil", "-verifystore", "root", "mitmproxy"],
                           capture_output=True, timeout=20)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def cmd_check() -> int:
    items = [
        ("管理员权限", is_admin(),
         "请关掉当前窗口，右键 PowerShell 选“以管理员身份运行”后再执行。"),
        ("mitmproxy 证书文件", CA_CERT.exists(),
         "双击“准备环境.cmd”，弹窗点“是”（它会生成证书文件并信任它）。"),
        ("证书已受信任", cert_trusted(),
         "双击“准备环境.cmd”，弹窗点“是”。"),
    ]
    wx = wechat.detect()
    if not wx["running"]:
        items.append(("电脑微信是 4.1.x", False, "没有找到正在运行的电脑微信：请先打开电脑微信并登录。"))
    else:
        version = str(wx["version"])
        items.append((f"电脑微信是 4.1.x（当前 {version or '未知'}）", version.startswith("4.1."),
                      "4.2 起视频号改成本地小程序，注入不进去：请装 4.1.x 并关闭微信的自动更新。"))
    ok = True
    for name, passed, hint in items:
        print(f"[{'通过' if passed else '未通过'}] {name}")
        if not passed:
            ok = False
            print(f"        怎么做：{hint}")
    print("全部通过，可以运行 probe 或 run。" if ok else "还有未通过的项目；本命令不会修改任何系统设置。")
    return 0 if ok else 1


def _make_master(bridge, probe_path: Path | None, diag_path: Path | None):
    """进程内 mitmproxy（只拦 WeChatAppEx.exe 访问视频号的两个主机）+ 注入插件。probe 和 run 共用。"""
    from mitmproxy import options
    from mitmproxy.tools.dump import DumpMaster

    from .addon import Injector

    opts = options.Options(mode=["local:WeChatAppEx.exe"], allow_hosts=list(ALLOW_HOSTS))
    master = DumpMaster(opts, with_termlog=True, with_dumper=False)
    master.addons.add(Injector(bridge, SCRIPT_PATH.read_text(encoding="utf-8"), probe_path, diag_path))
    return master


RELEASE_TIMEOUT_SEC = 5


async def _release_redirect(master) -> None:
    """收尾时先让转发程序（windows-redirector）停止拦截微信，再把它关掉。
    mitmproxy 12.3 的 shutdown 不做这一步：转发程序会继续把微信的流量（连查域名也算）送进这个已经不处理的进程，
    视频号就报「无法找到 DNS 地址」，一直到进程退出（真机：脚本停在「按回车关闭」时遇到）。
    每一步失败都不影响下一步，也不往外抛。"""
    try:
        ps = master.addons.get("proxyserver")
        if ps is not None:
            await asyncio.wait_for(ps.servers.update([]), RELEASE_TIMEOUT_SEC)   # 正规停法：内部会 set_intercept("")
    except Exception:
        pass
    try:
        from mitmproxy.proxy.mode_servers import LocalRedirectorInstance
        server = LocalRedirectorInstance._server
        if server is None:
            return
        LocalRedirectorInstance._instance = None
        try:
            server.set_intercept("")                                            # 上一步没生效时兜底
        finally:
            LocalRedirectorInstance._server = None
            server.close()
            await asyncio.wait_for(server.wait_closed(), RELEASE_TIMEOUT_SEC)
    except Exception:
        pass


async def _run_probe(probe_path: Path, diag_path: Path) -> None:
    from .bridge import PageBridge

    master = _make_master(PageBridge(), probe_path, diag_path)
    try:
        await master.run()
    finally:
        await _release_redirect(master)
        master.shutdown()


def cmd_probe() -> int:
    _disable_quick_edit()
    if not is_admin():
        print("需要管理员权限：请用“以管理员身份运行”的 PowerShell。先执行 check 看看缺什么。")
        return 1
    if not cert_trusted():
        print("证书还没信任：请双击小助手文件夹里的『准备环境.cmd』，在弹出的窗口里点『是』，然后再运行。")
        return 1
    stamp = time.strftime("%Y%m%d-%H%M%S")
    probe_path = data_dir() / f"probe-{stamp}.jsonl"
    diag_path = data_dir() / f"diag-{stamp}.log"
    print(f"探查记录（只含结构，不含内容）会写到：{probe_path}")
    print(f"诊断日志（只含主机、路径、状态，不含内容）：{diag_path}")
    print("请在电脑微信里打开视频号、一个博主主页、一个视频的评论区，看完按 Ctrl+C")
    try:
        asyncio.run(_run_probe(probe_path, diag_path))
    except KeyboardInterrupt:
        pass
    print(f"已结束。请把这两个文件的路径告诉我们：{probe_path}、{diag_path}")
    return 0


async def _run_helper(runner, bridge, diag_path: Path | None) -> int:
    """mitmproxy 和任务循环跑在同一个事件循环里；任何一边结束或 Ctrl+C 都一起收尾。
    返回 0=正常结束，1=有一边出错崩了（错误会打印出来）。"""
    stop = asyncio.Event()
    if not await runner.wait_until_cert(stop):        # 证书没信任不启动代理；Ctrl+C 或被移除配对就直接结束
        return 0
    master = _make_master(bridge, None, diag_path)
    proxy_task = asyncio.create_task(master.run())
    runner_task = asyncio.create_task(runner.run(stop))
    try:
        await asyncio.wait({proxy_task, runner_task}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop.set()
        await _release_redirect(master)
        master.shutdown()
        results = await asyncio.gather(proxy_task, runner_task, return_exceptions=True)
    rc = 0
    for name, result in zip(("代理（mitmproxy）", "任务循环"), results):
        if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
            print(f"{name}出错退出：{type(result).__name__}: {result}", flush=True)
            rc = 1
    return rc


def cmd_pair(server: str, code: str) -> int:
    from .platform import PlatformClient, PlatformError

    server = server.strip().rstrip("/")
    if "://" not in server:
        server = "http://" + server
    try:
        reply = PlatformClient(server, None).pair(code.strip().upper(), socket.gethostname(), package_version())
        helper_id, token = int(reply["helper_id"]), str(reply["token"])
        settings.save(server, helper_id, token)
    except PlatformError as exc:
        print(f"配对失败：{exc}")
        return 1
    except (KeyError, ValueError, TypeError):
        print("配对失败：平台返回的内容不对，请确认平台地址。")
        return 1
    except OSError as exc:
        print(f"配对成功，但保存到本机失败：{exc}")
        return 1
    print(f"配对成功（小助手编号 {helper_id}）。现在可以运行 python -m sph_helper run")
    return 0


def cmd_run() -> int:
    from .bridge import PageBridge
    from .guard import LocalGuard
    from .platform import PlatformClient
    from .runner import Runner

    _disable_quick_edit()
    cfg = settings.load()
    if not cfg:
        print("还没配对：请先运行 python -m sph_helper pair <平台地址> <配对码>")
        return 1
    if not is_admin():
        print("需要管理员权限：请用“以管理员身份运行”的 PowerShell。先执行 check 看看缺什么。")
        return 1
    bridge = PageBridge()
    runner = Runner(PlatformClient(cfg["server"], cfg["token"]), bridge, LocalGuard(data_dir() / "sent.json"),
                    cert_check=cert_trusted)
    diag_path = data_dir() / f"diag-{time.strftime('%Y%m%d-%H%M%S')}.log"
    print(f"小助手开始运行（平台 {cfg['server']}），按 Ctrl+C 停止。")
    rc = 0
    try:
        rc = asyncio.run(_run_helper(runner, bridge, diag_path))
    except KeyboardInterrupt:
        pass
    print("小助手已停止。")
    return 1 if (rc or runner.unauthorized) else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sph_helper", description="视频号评论小助手")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="环境检查（只读）")
    sub.add_parser("probe", help="探查（只读）")
    p_pair = sub.add_parser("pair", help="用配对码和平台配对")
    p_pair.add_argument("server", help="平台地址，例如 http://你的服务器地址:9021")
    p_pair.add_argument("code", help="平台上生成的 8 位配对码")
    sub.add_parser("run", help="正式运行：领任务、发评论、报结果")
    args = parser.parse_args(argv)
    if args.command == "check":
        return cmd_check()
    if args.command == "probe":
        return cmd_probe()
    if args.command == "pair":
        return cmd_pair(args.server, args.code)
    return cmd_run()


if __name__ == "__main__":
    sys.exit(main())
