"""网站名（定：CraneTalk）。用户看得到的地方都不再写旧名「视频号评论助手」；文件开头的注释不算。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHOWN = ["sph_reply/webui/index.html", "design/index.template.html", "sph_reply/webui/app.js",
         "sph_reply/webui/pages.js", "sph_reply/auth.py", "sph_reply/engine.py", "sph_reply/web.py"]


def test_old_name_is_gone_from_what_users_see():
    for rel in SHOWN:
        lines = (ROOT / rel).read_text(encoding="utf-8").splitlines()[1:]     # 第一行是文件说明注释
        assert not [n for n, line in enumerate(lines, 2) if "视频号评论助手" in line], rel


def test_new_name_in_title_sidebar_and_login():
    index = (ROOT / "sph_reply/webui/index.html").read_text(encoding="utf-8")
    assert "<title>CraneTalk</title>" in index and '<div class="brand-name">CraneTalk</div>' in index
    assert "' · CraneTalk'" in (ROOT / "sph_reply/webui/app.js").read_text(encoding="utf-8")
    assert "<h1>CraneTalk</h1>" in (ROOT / "sph_reply/auth.py").read_text(encoding="utf-8")
