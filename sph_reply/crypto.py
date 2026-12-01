"""登入憑證加密：AES-GCM。金鑰存在本機金鑰檔，Windows 上再用 DPAPI（本機範圍）包住。"""

from __future__ import annotations

import base64
import binascii
import os
import secrets
import sys
import time
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .auth import dpapi_protect, dpapi_unprotect

PREFIX = "v1:"
_DPAPI = b"DPAPI1:"
_RAW = b"RAW1:"


class CipherError(Exception):
    """解不開（金鑰不對、資料損壞、格式不認得）。訊息不含任何密文或金鑰。"""


class SessionCipher:
    def __init__(self, key_file: str | Path) -> None:
        self.key_file = Path(key_file)
        self._key: bytes | None = None

    def _load_key(self, creating: bool = False) -> bytes:
        """creating=True（加密路徑）：金鑰檔讀不出來就改名留存、換新金鑰；解密路徑則照實失敗。"""
        if self._key is not None:
            return self._key
        if self.key_file.exists():
            try:
                self._key = self._read_key()
            except CipherError:
                if not creating:
                    raise
                self._set_aside()
                self._key = self._create_key()
        else:
            self._key = self._create_key()
        return self._key

    def _set_aside(self) -> None:
        """壞掉的金鑰檔改名留存（絕不刪除）。"""
        try:
            self._read_key()                # 剛好被別的程序換成好的了：不要動它
            return
        except CipherError:
            pass
        aside = self.key_file.with_name(f"{self.key_file.name}.bad-{int(time.time())}-{secrets.token_hex(3)}")
        try:
            os.replace(self.key_file, aside)
        except FileNotFoundError:
            pass

    def _read_key(self) -> bytes:
        try:
            raw = self.key_file.read_bytes()
            if raw.startswith(_DPAPI):
                key = dpapi_unprotect(raw[len(_DPAPI):])
            elif raw.startswith(_RAW):
                key = raw[len(_RAW):]
            else:
                raise CipherError("金鑰檔格式不認得")
        except OSError as e:
            raise CipherError("金鑰檔讀不出來（可能換了機器）") from e
        if len(key) != 32:
            raise CipherError("金鑰檔內容不對")
        return key

    def _create_key(self) -> bytes:
        key = secrets.token_bytes(32)
        if sys.platform == "win32":
            data = _DPAPI + dpapi_protect(key, machine=True)
        else:
            data = _RAW + key
        self.key_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.key_file.with_name(f"{self.key_file.name}.{os.getpid()}-{secrets.token_hex(4)}.tmp")
        try:
            fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            try:
                os.link(tmp, self.key_file)     # 已有別人先建好就不覆蓋（兩個程序同時第一次啟動）
            except FileExistsError:
                return self._read_key()
            except OSError:
                if self.key_file.exists():
                    return self._read_key()
                os.replace(tmp, self.key_file)  # 不支援硬連結的檔案系統
            return key
        finally:
            tmp.unlink(missing_ok=True)

    def encrypt(self, data: bytes) -> str:
        nonce = secrets.token_bytes(12)
        return PREFIX + base64.b64encode(nonce + AESGCM(self._load_key(creating=True)).encrypt(nonce, data, None)).decode("ascii")

    def decrypt(self, text: str) -> bytes:
        if not isinstance(text, str) or not text.startswith(PREFIX):
            raise CipherError("密文格式不認得")
        try:
            raw = base64.b64decode(text[len(PREFIX):], validate=True)
        except (binascii.Error, ValueError) as e:
            raise CipherError("密文損壞") from e
        if len(raw) < 12 + 16:
            raise CipherError("密文損壞")
        try:
            return AESGCM(self._load_key()).decrypt(raw[:12], raw[12:], None)
        except InvalidTag as e:
            raise CipherError("解密失敗（金鑰不對或資料損壞）") from e
