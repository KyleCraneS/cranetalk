import json

import pytest
import requests

from sph_reply.client import ChannelsClient
from sph_reply.crypto import CipherError, SessionCipher
from sph_reply.store import Storage

COOKIE = "SECRET-COOKIE-VALUE-12345"


def make_account(storage):
    aid, _ = storage.upsert_account("channels", "u1", "号一", "", 1000)
    return aid


def test_round_trip(tmp_path):
    cipher = SessionCipher(tmp_path / "k.bin")
    text = cipher.encrypt("你好 cookie".encode("utf-8"))
    assert text.startswith("v1:")
    assert cipher.decrypt(text) == "你好 cookie".encode("utf-8")
    assert cipher.encrypt(b"x") != cipher.encrypt(b"x")      # nonce 每次不同


def test_ciphertext_does_not_contain_the_cookie(tmp_path):
    storage = Storage.sqlite()
    aid = make_account(storage)
    cipher = SessionCipher(tmp_path / "k.bin")
    storage.save_session(aid, {"cookies": {"sid": COOKIE}, "uin": "1"}, cipher, 2000)
    blob = storage.db.scalar("SELECT session_blob FROM accounts WHERE id = ?", (aid,))
    assert blob and COOKIE not in blob
    assert COOKIE.encode() not in (tmp_path / "k.bin").read_bytes()
    assert storage.db.scalar("SELECT session_saved_at FROM accounts WHERE id = ?", (aid,)) == 2000
    assert storage.load_session(aid, cipher)["cookies"] == {"sid": COOKIE}
    assert "session_blob" not in storage.get_account(aid)


def test_key_file_is_created_once_and_reused(tmp_path):
    path = tmp_path / "sub" / "k.bin"
    first = SessionCipher(path)
    text = first.encrypt(b"abc")
    assert path.exists()
    saved = path.read_bytes()
    second = SessionCipher(path)
    assert second.decrypt(text) == b"abc"
    assert path.read_bytes() == saved


def test_undecryptable_session_means_login_required(tmp_path):
    storage = Storage.sqlite()
    aid = make_account(storage)
    storage.save_session(aid, {"cookies": {"sid": COOKIE}}, SessionCipher(tmp_path / "a.bin"), 2000)
    assert storage.load_session(aid, SessionCipher(tmp_path / "other.bin")) is None
    assert storage.get_account(aid)["status"] == "login_required"


def test_missing_or_corrupt_session_means_login_required(tmp_path):
    storage = Storage.sqlite()
    aid = make_account(storage)
    cipher = SessionCipher(tmp_path / "k.bin")
    assert storage.load_session(aid, cipher) is None
    assert storage.get_account(aid)["status"] == "login_required"
    storage.set_account_status(aid, "active")
    storage.db.execute("UPDATE accounts SET session_blob = ? WHERE id = ?", ("v1:garbage!!", aid))
    assert storage.load_session(aid, cipher) is None
    assert storage.get_account(aid)["status"] == "login_required"
    # 解得開但不是 JSON 物件
    storage.db.execute("UPDATE accounts SET session_blob = ? WHERE id = ?", (cipher.encrypt(b"[1]"), aid))
    assert storage.load_session(aid, cipher) is None


def test_decrypt_errors_are_cipher_errors(tmp_path):
    cipher = SessionCipher(tmp_path / "k.bin")
    for bad in ("", "plain", "v2:AAAA", "v1:%%%", "v1:AAAA"):
        with pytest.raises(CipherError):
            cipher.decrypt(bad)


def test_export_and_import_session_round_trip():
    a = ChannelsClient(http=requests.Session())
    a.http.cookies.set("sid", COOKIE)
    a.uin, a.finder_username, a.nickname = "42", "v2_abc", "号一"
    state = a.export_session()
    assert set(state) == {"cookies", "uin", "finder_username", "nickname"}
    json.dumps(state)
    calls = []
    b = ChannelsClient(http=requests.Session())
    b.request = lambda *a_, **k: calls.append(1)         # import 不得呼叫後台
    b.import_session(state)
    assert not calls
    assert (b.uin, b.finder_username, b.nickname) == ("42", "v2_abc", "号一")
    assert requests.utils.dict_from_cookiejar(b.http.cookies) == {"sid": COOKIE}
    b.import_session({"cookies": "bad"})                  # 壞資料不丟例外


def test_unreadable_key_file_is_set_aside_on_next_save(tmp_path):
    storage = Storage.sqlite()
    aid = make_account(storage)
    path = tmp_path / "k.bin"
    storage.save_session(aid, {"cookies": {"sid": COOKIE}}, SessionCipher(path), 1000)
    path.write_bytes(b"garbage")
    cipher = SessionCipher(path)
    assert storage.load_session(aid, cipher) is None
    assert storage.get_account(aid)["status"] == "login_required"
    assert path.read_bytes() == b"garbage"                 # 解密路徑不動金鑰檔
    storage.save_session(aid, {"cookies": {"sid": "new"}}, cipher, 2000)
    assert storage.load_session(aid, SessionCipher(path)) == {"cookies": {"sid": "new"}}
    assert [p.read_bytes() for p in tmp_path.glob("k.bin.bad-*")] == [b"garbage"]
    assert not list(tmp_path.glob("*.tmp"))


def test_key_creation_leaves_no_temp_file(tmp_path):
    SessionCipher(tmp_path / "k.bin").encrypt(b"x")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["k.bin"]


def test_update_session_replaces_the_cookies_but_keeps_the_scan_time(tmp_path):
    """平台刷新过的凭证存回去：只换凭证，「上次扫码」的时间不变；不在用的号（要重新扫码、解绑）不存。"""
    storage = Storage.sqlite()
    aid = make_account(storage)
    cipher = SessionCipher(tmp_path / "k.bin")
    storage.save_session(aid, {"cookies": {"sid": "old"}}, cipher, 2000)
    storage.set_account_status(aid, "active")
    assert storage.update_session(aid, {"cookies": {"sid": "new"}}, cipher) is True
    assert storage.load_session(aid, cipher) == {"cookies": {"sid": "new"}}
    assert storage.db.scalar("SELECT session_saved_at FROM accounts WHERE id = ?", (aid,)) == 2000
    blob = storage.db.scalar("SELECT session_blob FROM accounts WHERE id = ?", (aid,))
    assert "new" not in blob
    storage.set_account_status(aid, "login_required")
    assert storage.update_session(aid, {"cookies": {"sid": "late"}}, cipher) is False
    storage.set_account_status(aid, "active")
    assert storage.load_session(aid, cipher) == {"cookies": {"sid": "new"}}
    storage.clear_session(aid)
    storage.set_account_status(aid, "unbound")
    assert storage.update_session(aid, {"cookies": {"sid": "late"}}, cipher) is False
    assert storage.db.scalar("SELECT session_blob FROM accounts WHERE id = ?", (aid,)) is None
