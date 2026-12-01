"""av（PyAV）依赖的约定：只在 Python 3.12 及以上装；老 Windows 上 PyAV 的 DLL 可能载不进；
平台代码里 av 只在 media_fetch.load_av 里导入，而且任何异常都当没装。"""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_pyproject_adds_av_only_for_python_312_and_up():
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
    av = [d for d in deps if d.replace(" ", "").lower().startswith("av")]
    assert av == ["av>=18.1.1,<19; python_version >= '3.12'"]          # 19 的 libSvtAv1Enc 在 Server 2012 R2 上载不进来


def test_lock_file_has_av_18_with_the_same_marker():
    lock = (ROOT / "uv.lock").read_text(encoding="utf-8")
    assert re.search(r'\[\[package\]\]\nname = "av"\nversion = "18\.', lock)
    assert '{ name = "av", marker = "python_full_version >= \'3.12\'", specifier = ">=18.1.1,<19" }' in lock


def test_av_is_imported_only_inside_load_av():
    hits = []
    for path in (ROOT / "sph_reply").rglob("*.py"):
        for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.match(r"\s*(import|from)\s+av\b", line):
                hits.append((path.name, line.strip()))
    assert hits == [("media_fetch.py", "import av  # noqa: PLC0415")]
