"""视频号视频解密：用 ISAAC64 密钥流异或文件前 131072 字节。

算法出处和授权：
- ISAAC64 是 Bob Jenkins 1996 年公开的伪随机数算法，作者声明为公有领域（public domain），可以自由使用。
  这里按算法本身用 Python 重写，没有复制任何第三方代码。
- 视频号的用法（种子放进 randrsl[0]、其余为 0，randinit 后跑一次 isaac64；结果从每块 256 个字的第 255 个往下取，
  每个 64 位字按大端写成 8 字节，与文件前 131072 字节逐字节异或）参考了开源项目 JohnABC/WechatSphDecrypt
  （Go）的公开说明，并用它的输出（经 changtimwu/wechat-video-downloader 的测试数据）核对；
   真机运行 2 在使用者电脑上用同一份实现解开了真视频（见 docs/research/2026-11-13-channels-video-media.md）。

钥匙（decode_key）是十进制的无符号 64 位整数，只在本机使用：不写日志、不进错误信息、不上传平台。
"""
from __future__ import annotations

import struct
from pathlib import Path

ENC_LEN = 131072                   # 只有前 131072 字节被加密
M64 = (1 << 64) - 1
GOLDEN_RATIO64 = 0x9E3779B97F4A7C13


def _mix(a: int, b: int, c: int, d: int, e: int, f: int, g: int, h: int) -> tuple[int, ...]:
    a = (a - e) & M64; f ^= h >> 9; h = (h + a) & M64                  # noqa: E702
    b = (b - f) & M64; g ^= (a << 9) & M64; a = (a + b) & M64          # noqa: E702
    c = (c - g) & M64; h ^= b >> 23; b = (b + c) & M64                 # noqa: E702
    d = (d - h) & M64; a ^= (c << 15) & M64; c = (c + d) & M64         # noqa: E702
    e = (e - a) & M64; b ^= d >> 14; d = (d + e) & M64                 # noqa: E702
    f = (f - b) & M64; c ^= (e << 20) & M64; e = (e + f) & M64         # noqa: E702
    g = (g - c) & M64; d ^= f >> 17; f = (f + g) & M64                 # noqa: E702
    h = (h - d) & M64; e ^= (g << 14) & M64; g = (g + h) & M64         # noqa: E702
    return a, b, c, d, e, f, g, h


class _Isaac64:
    def __init__(self, seed: int) -> None:
        self.rsl = [0] * 256
        self.rsl[0] = seed & M64
        self.mm = [0] * 256
        self.aa = self.bb = self.cc = 0
        s = (GOLDEN_RATIO64,) * 8
        for _ in range(4):
            s = _mix(*s)
        for src in (self.rsl, self.mm):            # 第二遍读的是第一遍刚写进 mm 的值
            for i in range(0, 256, 8):
                s = _mix(*[(s[j] + src[i + j]) & M64 for j in range(8)])
                self.mm[i:i + 8] = s
        self.refill()

    def refill(self) -> None:
        mm, rsl = self.mm, self.rsl
        self.cc = (self.cc + 1) & M64
        a, b = self.aa, (self.bb + self.cc) & M64
        for i in range(256):
            step = i & 3
            if step == 0:
                a = ~(a ^ (a << 21)) & M64
            elif step == 1:
                a ^= a >> 5
            elif step == 2:
                a ^= (a << 12) & M64
            else:
                a ^= a >> 33
            a = (a + mm[i ^ 128]) & M64
            x = mm[i]
            y = (mm[(x >> 3) & 255] + a + b) & M64
            mm[i] = y
            b = (mm[(y >> 11) & 255] + x) & M64
            rsl[i] = b
        self.aa, self.bb = a, b


def parse_key(decode_key: str) -> int:
    """钥匙转成 uint64；不是十进制数字或超出范围就抛 ValueError（错误信息里不带钥匙本身）。"""
    text = str(decode_key).strip()
    if not (text.isascii() and text.isdigit()):
        raise ValueError("解密钥匙不是数字")
    value = int(text)
    if value > M64:
        raise ValueError("解密钥匙超出范围")
    return value


def keystream(decode_key: str, length: int = ENC_LEN) -> bytes:
    """前 length 字节的密钥流。"""
    gen, out = _Isaac64(parse_key(decode_key)), bytearray()
    while len(out) < length:
        out += struct.pack(">256Q", *reversed(gen.rsl))   # 一块：rsl[255] … rsl[0]，各自大端
        gen.refill()
    return bytes(out[:length])


def _xor(data: bytes, stream: bytes) -> bytes:
    n = len(data)
    return (int.from_bytes(data, "big") ^ int.from_bytes(stream[:n], "big")).to_bytes(n, "big")


def decrypt_head(path: Path, decode_key: str) -> None:
    """原地异或文件前 min(131072, 文件大小) 字节；加密和解密是同一个操作。"""
    with Path(path).open("r+b") as fh:
        head = fh.read(ENC_LEN)
        if not head:
            return
        out = _xor(head, keystream(decode_key, len(head)))
        fh.seek(0)
        fh.write(out)
