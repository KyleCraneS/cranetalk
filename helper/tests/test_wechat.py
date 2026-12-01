from sph_helper import wechat


def test_wechat_detect_parses_version():
    procs = [(4, "System"), (100, "explorer.exe"), (200, "Weixin.exe"), (201, "WeChatAppEx.exe")]
    paths = {200: r"C:\Program Files\Tencent\Weixin\Weixin.exe"}
    versions = {r"C:\Program Files\Tencent\Weixin\Weixin.exe": "4.1.2.17"}
    got = wechat.detect(lambda: procs, lambda pid: paths.get(pid, ""), lambda p: versions.get(p, ""))
    assert got == {"running": True, "version": "4.1.2.17"}


def test_wechat_detect_not_running_and_unreadable():
    assert wechat.detect(lambda: [(1, "explorer.exe")], lambda pid: "", lambda p: "") == {"running": False, "version": ""}
    # 在运行但路径读不到：running 为真、版本为空
    assert wechat.detect(lambda: [(7, "WEIXIN.EXE")], lambda pid: "", lambda p: "") == {"running": True, "version": ""}

    def boom():
        raise OSError("拒绝访问")

    assert wechat.detect(boom) == {"running": False, "version": ""}


def test_wechat_detect_real_call_does_not_crash():
    out = wechat.detect()
    assert set(out) == {"running", "version"} and isinstance(out["running"], bool)
