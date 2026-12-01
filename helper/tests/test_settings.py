import sys

import pytest

from sph_helper import dpapi, settings


@pytest.fixture
def fake_dpapi(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(dpapi, "protect", lambda b: b"ENC:" + b[::-1])
    monkeypatch.setattr(dpapi, "unprotect", lambda b: b[4:][::-1])
    return tmp_path / "sph-helper"


def test_token_only_in_dpapi_file(fake_dpapi):
    assert settings.load() == {}
    settings.save("http://1.2.3.4:9021", 7, "sphh_secret")
    assert settings.load() == {"server": "http://1.2.3.4:9021", "helper_id": 7, "token": "sphh_secret"}
    assert "sphh_secret" not in (fake_dpapi / "helper.json").read_text(encoding="utf-8")
    assert b"sphh_secret" not in (fake_dpapi / "token.dpapi").read_bytes()


def test_load_corrupt_returns_empty(fake_dpapi):
    settings.save("http://s", 1, "t")
    (fake_dpapi / "helper.json").write_text("坏了", encoding="utf-8")
    assert settings.load() == {}


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI 只在 Windows 上")
def test_real_dpapi_roundtrip():
    blob = dpapi.protect("令牌-abc".encode("utf-8"))
    assert b"abc" not in blob
    assert dpapi.unprotect(blob).decode("utf-8") == "令牌-abc"


def test_cli_run_without_pairing(monkeypatch, tmp_path, capsys):
    from sph_helper.__main__ import main

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert main(["run"]) == 1
    assert "还没配对" in capsys.readouterr().out
