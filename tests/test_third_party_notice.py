"""随 sph_reply 一起分发的第三方授权说明（PyAV、FFmpeg、x264、x265）。"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NOTICE = ROOT / "sph_reply" / "THIRD_PARTY_NOTICES.txt"


def text() -> str:
    return NOTICE.read_bytes().decode("utf-8-sig")


def test_notice_is_utf8_bom_crlf_and_has_an_ascii_name():
    raw = NOTICE.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b"")
    assert NOTICE.name.isascii()                      # 老 Windows 服务器解压 zip 时，中文文件名可能乱码


def test_notice_names_the_exact_versions_licenses_and_sources():
    t = text()
    for must in ("PyAV 18.1.1", "BSD-3-Clause", "FFmpeg 8.1.3", "LGPL-3.0-or-later", "x264", "x265", "GPL-2.0-or-later",
                 "https://github.com/PyAV-Org/PyAV/tree/v18.1.1", "https://ffmpeg.org/releases/ffmpeg-8.1.3.tar.xz",
                 "https://github.com/Multicorewareinc/x265/releases/download/4.3/x265_4.3.tar.gz",
                 "av-18.1.1.dist-info\\licenses", "不对外分发"):
        assert must in t, must


def test_notice_says_why_the_gpl_libraries_stay_and_how_much_the_package_grows():
    t = text()
    assert "删掉其中任何一个，import av 都会失败" in t and "不调用这两个编码器" in t
    assert "29 MB" in t and "78 MB" in t and "27 到 29 MB" in t
