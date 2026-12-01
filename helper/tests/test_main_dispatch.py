import pytest

import sph_helper.__main__ as m


def test_every_subcommand_reaches_its_function(monkeypatch):
    calls = []
    monkeypatch.setattr(m, "cmd_check", lambda: calls.append("check") or 0)
    monkeypatch.setattr(m, "cmd_probe", lambda: calls.append("probe") or 0)
    monkeypatch.setattr(m, "cmd_pair", lambda s, c: calls.append(("pair", s, c)) or 0)
    monkeypatch.setattr(m, "cmd_run", lambda: calls.append("run") or 0)
    for argv in (["check"], ["probe"], ["pair", "http://s", "ABCD2345"], ["run"]):
        assert m.main(argv) == 0
    assert calls == ["check", "probe", ("pair", "http://s", "ABCD2345"), "run"]


def test_cmd_probe_defined_and_runs_with_fake_launcher(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    started = []

    async def fake_probe(probe_path, diag_path):
        started.append((probe_path.name.startswith("probe-"), diag_path.name.startswith("diag-")))

    monkeypatch.setattr(m, "is_admin", lambda: True)
    monkeypatch.setattr(m, "cert_trusted", lambda: True)
    monkeypatch.setattr(m, "_run_probe", fake_probe)
    assert m.main(["probe"]) == 0
    assert started == [(True, True)]
    assert "已结束" in capsys.readouterr().out


def test_cmd_probe_needs_admin(monkeypatch, capsys):
    monkeypatch.setattr(m, "is_admin", lambda: False)
    monkeypatch.setattr(m, "_run_probe", lambda *a: pytest.fail("不该启动"))
    assert m.main(["probe"]) == 1
    assert "管理员" in capsys.readouterr().out


# ---- 真机发现：在窗口里点一下（快速编辑）会卡住打印，代理跟着停，视频号断网 ----

class FakeKernel32:
    def __init__(self, mode, has_console=True):
        self.mode, self.has_console, self.set_to = mode, has_console, None

    def GetStdHandle(self, n):
        assert n == -10                                          # 标准输入句柄
        return 7

    def GetConsoleMode(self, handle, ref):
        if not self.has_console:
            return 0
        ref._obj.value = self.mode
        return 1

    def SetConsoleMode(self, handle, mode):
        self.set_to = mode
        return 1


def test_disable_quick_edit_clears_only_that_bit():
    k = FakeKernel32(0x01F7)                                     # 含快速编辑 0x40
    assert m._disable_quick_edit(k) is True
    assert k.set_to == (0x01F7 | 0x0080) & ~0x0040              # 加扩展标志、去快速编辑，其余不动


def test_disable_quick_edit_without_console_does_nothing():
    k = FakeKernel32(0, has_console=False)
    assert m._disable_quick_edit(k) is False and k.set_to is None


def test_run_and_probe_turn_off_quick_edit_first(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(m, "_disable_quick_edit", lambda k32=None: calls.append("off") or True)
    monkeypatch.setattr(m, "is_admin", lambda: True)
    monkeypatch.setattr(m, "cert_trusted", lambda: True)

    async def fake_probe(probe_path, diag_path):
        calls.append("probe")

    monkeypatch.setattr(m, "_run_probe", fake_probe)
    m.main(["probe"])
    monkeypatch.setattr(m.settings, "load", lambda: None)
    m.main(["run"])
    assert calls == ["off", "probe", "off"]


# ---- 真机发现：mitmproxy 12.3 停下时不叫转发程序停止拦截，进程没退出前视频号查不到域名 ----

class FakeRedirector:
    def __init__(self, calls, fail=False):
        self.calls, self.fail = calls, fail

    def set_intercept(self, spec):
        self.calls.append(("intercept", spec))

    def close(self):
        self.calls.append("close")
        if self.fail:
            raise OSError("pipe gone")

    async def wait_closed(self):
        self.calls.append("closed")


class FakeServers:
    def __init__(self, calls, fail=False):
        self.calls, self.fail = calls, fail

    async def update(self, modes):
        self.calls.append(("update", list(modes)))
        if self.fail:
            raise RuntimeError("boom")
        return True


class FakeAddons:
    def __init__(self, ps):
        self.ps = ps

    def get(self, name):
        return self.ps if name == "proxyserver" else None


class FakeMasterForRelease:
    def __init__(self, calls, fail=False):
        self.addons = FakeAddons(type("PS", (), {"servers": FakeServers(calls, fail)})())


def test_release_redirect_stops_intercept_then_closes_daemon(monkeypatch):
    import asyncio

    from mitmproxy.proxy import mode_servers
    calls = []
    monkeypatch.setattr(mode_servers.LocalRedirectorInstance, "_server", FakeRedirector(calls))
    asyncio.run(m._release_redirect(FakeMasterForRelease(calls)))
    assert calls == [("update", []), ("intercept", ""), "close", "closed"]   # 先停拦截、再关掉转发程序
    assert mode_servers.LocalRedirectorInstance._server is None


def test_release_redirect_keeps_going_when_a_step_fails(monkeypatch):
    import asyncio

    from mitmproxy.proxy import mode_servers
    calls = []
    monkeypatch.setattr(mode_servers.LocalRedirectorInstance, "_server", FakeRedirector(calls, fail=True))
    asyncio.run(m._release_redirect(FakeMasterForRelease(calls, fail=True)))   # 不抛错
    assert ("intercept", "") in calls                                           # 停拦截这一步照样做了


def test_release_redirect_without_daemon_does_nothing_harmful(monkeypatch):
    import asyncio

    from mitmproxy.proxy import mode_servers
    calls = []
    monkeypatch.setattr(mode_servers.LocalRedirectorInstance, "_server", None)
    asyncio.run(m._release_redirect(FakeMasterForRelease(calls)))
    assert calls == [("update", [])]


class FakeLoopMaster:
    def __init__(self, calls):
        import asyncio
        self.calls, self.exit = calls, asyncio.Event()

    async def run(self):
        await self.exit.wait()

    def shutdown(self):
        self.calls.append("shutdown")
        self.exit.set()


def test_run_helper_releases_redirect_before_shutdown(monkeypatch):
    import asyncio
    calls = []
    master = FakeLoopMaster(calls)
    monkeypatch.setattr(m, "_make_master", lambda *a: master)

    async def fake_release(mst):
        assert mst is master
        calls.append("release")

    monkeypatch.setattr(m, "_release_redirect", fake_release)

    class Runner:
        async def wait_until_cert(self, stop):
            return True

        async def run(self, stop):
            calls.append("runner-done")

    assert asyncio.run(m._run_helper(Runner(), None, None)) == 0
    assert calls == ["runner-done", "release", "shutdown"]


def test_run_probe_releases_redirect_before_shutdown(monkeypatch, tmp_path):
    import asyncio
    calls = []

    class ProbeMaster(FakeLoopMaster):
        async def run(self):
            calls.append("run")                                  # 探查正常是被 Ctrl+C 打断；这里直接结束

    master = ProbeMaster(calls)
    monkeypatch.setattr(m, "_make_master", lambda *a: master)

    async def fake_release(mst):
        calls.append("release")

    monkeypatch.setattr(m, "_release_redirect", fake_release)
    asyncio.run(m._run_probe(tmp_path / "p.jsonl", tmp_path / "d.log"))
    assert calls == ["run", "release", "shutdown"]


# ---- 最终审查修正：mitmproxy 只拦视频号相关主机 ----

def test_make_master_only_intercepts_channels_hosts(monkeypatch):
    import mitmproxy.tools.dump as dump

    from sph_helper.bridge import PageBridge
    seen = {}

    class FakeMaster:
        def __init__(self, opts, **kw):
            seen["opts"] = opts
            self.addons = self

        def add(self, addon):
            seen["addon"] = addon

    monkeypatch.setattr(dump, "DumpMaster", FakeMaster)
    m._make_master(PageBridge(), None, None)                     # probe 和 run 都走这里
    opts = seen["opts"]
    assert opts.mode == ["local:WeChatAppEx.exe"]
    assert list(opts.allow_hosts) == list(m.ALLOW_HOSTS) and opts.allow_hosts


@pytest.mark.parametrize("host,allowed", [
    ("channels.weixin.qq.com:443", True), ("res.wx.qq.com:443", True), ("CHANNELS.weixin.qq.com:443", True),
    ("channels.weixin.qq.com", True),
    ("evilchannels.weixin.qq.com.example:443", False), ("channels.weixin.qq.com.example:443", False),
    ("xchannels.weixin.qq.com:443", False), ("res.wx.qq.com.evil.cn:443", False), ("finder.video.qq.com:443", False),
    ("weixin.qq.com:443", False), ("112.60.1.2:443", False),
])
def test_allow_hosts_patterns_are_anchored(host, allowed):
    import re
    # mitmproxy 用 re.search(规则, "主机:端口", re.IGNORECASE) 比对
    assert any(re.search(rx, host, re.IGNORECASE) for rx in m.ALLOW_HOSTS) is allowed


# ---- 证书没信任就不拦截 ----

def test_run_waits_for_cert_then_starts_proxy(monkeypatch):
    import asyncio
    calls = []
    master = FakeLoopMaster(calls)

    def make_master(*a):
        calls.append("make_master")
        return master

    async def fake_release(mst):
        calls.append("release")

    monkeypatch.setattr(m, "_make_master", make_master)
    monkeypatch.setattr(m, "_release_redirect", fake_release)

    class Runner:
        async def wait_until_cert(self, stop):
            calls.append("wait-cert")
            return True

        async def run(self, stop):
            calls.append("runner-done")

    assert asyncio.run(m._run_helper(Runner(), None, None)) == 0
    assert calls[:2] == ["wait-cert", "make_master"]


def test_ctrl_c_while_waiting_never_starts_proxy(monkeypatch):
    import asyncio
    monkeypatch.setattr(m, "_make_master", lambda *a: pytest.fail("不该建代理"))
    monkeypatch.setattr(m, "_release_redirect", lambda *a: pytest.fail("不该动转发程序"))

    class Runner:
        async def wait_until_cert(self, stop):
            return False

        async def run(self, stop):
            pytest.fail("不该跑任务循环")

    assert asyncio.run(m._run_helper(Runner(), None, None)) == 0


def test_cmd_run_hands_cert_check_to_runner(monkeypatch):
    seen = {}

    class FakeRunner:
        unauthorized = False

        def __init__(self, client, bridge, guard, **kw):
            seen.update(kw)

    monkeypatch.setattr(m, "_disable_quick_edit", lambda k32=None: True)
    monkeypatch.setattr(m.settings, "load", lambda: {"server": "http://s", "token": "t"})
    monkeypatch.setattr(m, "is_admin", lambda: True)
    monkeypatch.setattr("sph_helper.runner.Runner", FakeRunner)

    async def fake_helper(runner, bridge, diag):
        return 0

    monkeypatch.setattr(m, "_run_helper", fake_helper)
    assert m.cmd_run() == 0
    assert seen["cert_check"] is m.cert_trusted


def test_probe_refuses_without_trusted_cert(monkeypatch, capsys):
    monkeypatch.setattr(m, "_disable_quick_edit", lambda k32=None: True)
    monkeypatch.setattr(m, "is_admin", lambda: True)
    monkeypatch.setattr(m, "cert_trusted", lambda: False)
    monkeypatch.setattr(m, "_run_probe", lambda *a: pytest.fail("不该启动"))
    assert m.main(["probe"]) == 1
    assert "准备环境.cmd" in capsys.readouterr().out


def test_package_version_reads_version_file(tmp_path, monkeypatch):
    from sph_helper import __version__
    from sph_helper.version import package_version
    (tmp_path / "runtime").mkdir()
    monkeypatch.setattr("sys.executable", str(tmp_path / "runtime" / "python.exe"))
    assert package_version() == __version__                    # 没有 VERSION 文件：退回包内版本
    (tmp_path / "VERSION").write_text("20261113-h5\n", encoding="utf-8")
    assert package_version() == "20261113-h5"
    (tmp_path / "VERSION").write_text("  \n", encoding="utf-8")
    assert package_version() == __version__                    # 空文件也退回
