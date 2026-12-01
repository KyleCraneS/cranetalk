"""放上公网需要的部分：登录密码、连续输错锁定、公网地址、健康检查、从加密文件读 AI 密钥、设密码命令。"""
import json
import sys
import time

import pytest
from fastapi.testclient import TestClient

from sph_reply import auth, generator
from sph_reply.cli import main
from sph_reply.config import load_config
from sph_reply.demo import DemoClient
from sph_reply.engine import Engine
from sph_reply.store import Store
from sph_reply.web import create_app

NOON = int(time.mktime((2026, 11, 11, 12, 0, 0, 0, 0, -1)))
H = {"X-Requested-With": "sph-reply"}
PASSWORD = "correct horse battery 9"


def platform(tmp_path, hosts=frozenset({"testserver"})):
    cfg = load_config()
    cfg["reply"].update(mode="review", fallback_templates=["谢谢"])
    engine = Engine(Store(), cfg, client=DemoClient(NOON), completer=None, clock=lambda: NOON, spawn=lambda fn: fn())
    engine.tick()
    pw = tmp_path / "web_password.json"
    pw.write_text(json.dumps(auth.hash_password(PASSWORD)), encoding="utf-8")
    gate = auth.Gate(pw, clock=lambda: clock_box[0])
    return TestClient(create_app(engine, allowed_hosts=set(hosts), gate=gate)), engine, gate


clock_box = [NOON]


@pytest.fixture(autouse=True)
def _reset_clock():
    clock_box[0] = NOON


def login(c, password=PASSWORD):
    return c.post("/login", data={"password": password}, follow_redirects=False)


# ---- 密码 ----

def test_password_hash_does_not_contain_the_password_and_verifies():
    h = auth.hash_password(PASSWORD)
    assert PASSWORD not in json.dumps(h) and h["algo"] == "scrypt"
    assert auth.verify_password(PASSWORD, h) and not auth.verify_password(PASSWORD + "x", h)
    assert auth.hash_password(PASSWORD)["salt"] != h["salt"]


def test_everything_needs_login_except_the_login_page_and_health(tmp_path):
    c, _, _ = platform(tmp_path)
    assert c.get("/api/state").status_code == 401
    assert c.post("/api/pause", json={"paused": True}, headers=H).status_code == 401
    assert c.get("/api/export.csv").status_code == 401
    page = c.get("/", follow_redirects=False)
    assert page.status_code == 200 and 'name="password"' in page.text and "/static/app.js" not in page.text
    assert c.get("/static/app.js").status_code == 401
    health = c.get("/health")
    assert health.status_code == 200 and health.json()["ok"] is True
    assert "演示账号" not in health.text                       # 健康检查不泄露账号


def test_logging_in_opens_the_platform_and_logging_out_closes_it(tmp_path):
    c, _, _ = platform(tmp_path)
    r = login(c)
    assert r.status_code == 303 and r.headers["location"] == "/"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert c.get("/api/state").status_code == 200
    assert "/static/app.js" in c.get("/").text and c.get("/static/app.js").status_code == 200
    assert c.get("/api/state").json()["auth"] is True
    assert c.post("/api/logout", headers=H).status_code == 200
    assert c.get("/api/state").status_code == 401


def test_a_wrong_password_is_refused_without_saying_why(tmp_path):
    c, _, _ = platform(tmp_path)
    r = login(c, "nope")
    assert r.status_code == 401 and 'name="password"' in r.text and "密码不对" in r.text
    assert c.get("/api/state").status_code == 401


def test_repeated_wrong_passwords_lock_login_for_a_while(tmp_path):
    c, _, _ = platform(tmp_path)
    for _ in range(5):
        assert login(c, "nope").status_code == 401
    r = login(c)                                            # 密码对了也先不让进
    assert r.status_code == 429 and "分钟后再试" in r.text
    clock_box[0] = NOON + 16 * 60
    assert login(c).status_code == 303


def test_a_forged_session_cookie_does_not_work(tmp_path):
    c, _, _ = platform(tmp_path)
    c.cookies.set("sph_session", "made-up-token")
    assert c.get("/api/state").status_code == 401


def test_sessions_expire(tmp_path):
    c, _, gate = platform(tmp_path)
    login(c)
    clock_box[0] = NOON + gate.max_age + 1
    assert c.get("/api/state").status_code == 401


def test_login_form_from_another_site_is_refused(tmp_path):
    c, _, _ = platform(tmp_path)
    r = c.post("/login", data={"password": PASSWORD}, headers={"Origin": "https://evil.example"}, follow_redirects=False)
    assert r.status_code == 403


def test_without_a_password_file_the_public_server_refuses_to_start(tmp_path):
    with pytest.raises(auth.AuthNotConfigured):
        auth.Gate(tmp_path / "missing.json")


def test_local_use_without_a_gate_still_works_as_before(tmp_path):
    cfg = load_config()
    engine = Engine(Store(), cfg, client=DemoClient(NOON), completer=None, clock=lambda: NOON, spawn=lambda fn: fn())
    c = TestClient(create_app(engine, allowed_hosts={"testserver"}))
    s = c.get("/api/state").json()
    assert s["auth"] is False


# ---- 公网地址 ----

def test_public_host_names_from_config_are_allowed(tmp_path):
    c, _, _ = platform(tmp_path, hosts={"203.0.113.10:9021"})
    assert c.get("/health", headers={"Host": "203.0.113.10:9021"}).status_code == 200
    assert c.get("/health", headers={"Host": "evil.example"}).status_code == 403


def test_cli_builds_the_host_list_from_config():
    cfg = load_config()
    cfg["web"].update(host="0.0.0.0", port=9021, public_hosts=["203.0.113.10:9021", "sph.example.cn"])
    from sph_reply.cli import allowed_hosts
    hosts = allowed_hosts(cfg["web"], 9021)
    assert {"127.0.0.1:9021", "localhost:9021", "203.0.113.10:9021", "sph.example.cn"} <= hosts


# ---- AI 密钥从加密文件读 ----

@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
def test_ai_key_can_come_from_a_dpapi_file(tmp_path, monkeypatch):
    monkeypatch.delenv("SPH_TEST_NO_KEY", raising=False)
    key_file = tmp_path / "ai_key.dpapi"
    key_file.write_bytes(auth.dpapi_protect(b"sk-test-123"))
    assert b"sk-test-123" not in key_file.read_bytes()
    assert generator.get_api_key("SPH_TEST_NO_KEY", str(key_file)) == "sk-test-123"
    completer = generator.make_completer({"provider": "openai", "model": "m", "base_url": "http://203.0.113.9:6628/v1",
                                          "api_key_env": "SPH_TEST_NO_KEY", "api_key_file": str(key_file)})
    assert completer is not None


def test_a_missing_key_file_just_means_no_ai(tmp_path, monkeypatch):
    monkeypatch.delenv("SPH_TEST_NO_KEY", raising=False)
    assert generator.get_api_key("SPH_TEST_NO_KEY", str(tmp_path / "none.dpapi")) in ("", generator.get_api_key("SPH_TEST_NO_KEY"))


# ---- 设密码命令 ----

def test_passwd_command_asks_twice_and_stores_only_a_hash(tmp_path, monkeypatch):
    answers = iter([PASSWORD, PASSWORD])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    assert main(["--dir", str(tmp_path), "passwd"]) == 0
    saved = json.loads((tmp_path / "data" / "web_password.json").read_text(encoding="utf-8"))
    assert auth.verify_password(PASSWORD, saved) and PASSWORD not in json.dumps(saved)


def test_passwd_refuses_short_or_mismatched_passwords(tmp_path, monkeypatch):
    for pair in (["short", "short"], [PASSWORD, PASSWORD + "x"]):
        answers = iter(pair)
        monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
        assert main(["--dir", str(tmp_path), "passwd"]) == 1
    assert not (tmp_path / "data" / "web_password.json").exists()
