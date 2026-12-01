"""`check` 的证书提示要对安装包使用者成立。"""
from sph_helper import __main__ as m


def test_cert_hints(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(m, "CA_CERT", tmp_path / "missing.cer")
    monkeypatch.setattr(m, "is_admin", lambda: True)
    monkeypatch.setattr(m, "cert_trusted", lambda: False)
    monkeypatch.setattr(m.wechat, "detect", lambda: {"running": True, "version": "4.1.0"})
    assert m.cmd_check() == 1
    out = capsys.readouterr().out
    assert out.count("双击“准备环境.cmd”，弹窗点“是”") == 2     # 证书文件缺失、证书未信任，两条都是新流程的说法
    assert "检查环境.cmd" not in out and "certutil" not in out and "管理员终端" not in out
    assert "见 README" not in out
