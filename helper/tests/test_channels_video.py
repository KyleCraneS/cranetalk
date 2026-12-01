"""视频号视频解密（ISAAC64 密钥流异或前 131072 字节）。"""
import hashlib

import pytest

from sph_helper import channels_video
from sph_helper.channels_video import ENC_LEN, decrypt_head, keystream

# Go 参考实现（JohnABC/WechatSphDecrypt）对 131072 个零字节异或的结果：(钥匙, 前 16 字节, 全部的 sha256)。
#  真机运行 2 在使用者电脑上 4 组都对上，同一份实现解开了真视频。
GOLDEN = [
    ("0", "9d39247e33776d412af7398005aaa5c7", "e1662af3b7e59867c919ad19055fc8cecea2b154d37e1459b2f96d1da14cef1f"),
    ("930220499", "12a58ee29bfd4ddf7b79fb892aba9a1b", "33077ca0aa580e429ceb3f86f436fd571faeaa9d804e2c7266fc299478530a3e"),
    ("2136343393", "23766a3699fb876a75d5a232994844ab", "49b96d6fc75ba5215fbb773ce98f6b20f6441a7ac40abc9582b1e42c5f3cd9d8"),
    (str(2 ** 64 - 1), "7c38fd3a2e7cd8ad64081892c82430f3", "5afbffd76305e81467f97c6370fa07916e9b197611bf5c357a854eb92a6354a1"),
]


def test_keystream_matches_reference_prefix():
    assert keystream("1234567890")[:16].hex() == "2cc68a3743edb02432fd0572d6b8f876"
    assert len(keystream("1234567890")) == ENC_LEN == 131072
    assert keystream("1234567890", 16).hex() == "2cc68a3743edb02432fd0572d6b8f876"


@pytest.mark.parametrize("key,head,digest", GOLDEN)
def test_keystream_matches_go_reference(key, head, digest):
    ks = keystream(key)
    assert ks[:16].hex() == head and hashlib.sha256(ks).hexdigest() == digest


@pytest.mark.parametrize("bad", ["", "abc", "-1", "12.5", str(2 ** 64), "１２３"])
def test_bad_key_is_rejected_without_echoing_it(bad):
    with pytest.raises(ValueError) as e:
        keystream(bad)
    if bad:
        assert bad not in str(e.value)                 # 钥匙不进错误信息


def test_decrypt_head_roundtrip(tmp_path):
    body = bytes(range(256)) * 1200                    # 307200 字节，比加密段长
    path = tmp_path / "v.mp4"
    path.write_bytes(body)
    decrypt_head(path, "2136343393")
    once = path.read_bytes()
    assert len(once) == len(body)
    assert once[:ENC_LEN] != body[:ENC_LEN]
    assert once[ENC_LEN:] == body[ENC_LEN:]            # 只动前 131072 字节
    assert bytes(a ^ b for a, b in zip(once[:64], body[:64])) == keystream("2136343393", 64)
    decrypt_head(path, "2136343393")
    assert path.read_bytes() == body                   # 异或两次还原


def test_decrypt_head_short_file(tmp_path):
    path = tmp_path / "short.bin"
    path.write_bytes(b"\x00" * 100)
    decrypt_head(path, "1234567890")
    assert path.read_bytes() == keystream("1234567890", 100)
    empty = tmp_path / "empty.bin"
    empty.write_bytes(b"")
    decrypt_head(empty, "1234567890")
    assert empty.read_bytes() == b""


def test_module_header_names_algorithm_source_and_license():
    doc = channels_video.__doc__ or ""
    assert "ISAAC64" in doc and "Bob Jenkins" in doc and "公有领域" in doc
