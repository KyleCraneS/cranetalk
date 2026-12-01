"""把翡翠设计稿的样式和图示组装成平台的 app.css 和 index.html（只在改版时跑一次）。

用法：uv run python design/build_ui.py
之后直接改 sph_reply/webui/ 里的文件即可。
"""
import re
from pathlib import Path

HERE = Path(__file__).parent
UI = HERE.parent / "sph_reply" / "webui"

EXTRA_ICONS = {
    "x": '<path d="m6 6 12 12M18 6 6 18"/>',
    "trash": '<path d="M4 6.5h16"/><path d="M9 6.5V5a1.5 1.5 0 0 1 1.5-1.5h3A1.5 1.5 0 0 1 15 5v1.5"/>'
             '<path d="m6 6.5.8 12.1a2 2 0 0 0 2 1.9h6.4a2 2 0 0 0 2-1.9L18 6.5"/><path d="M10 11v5M14 11v5"/>',
    "download": '<path d="M12 4v11"/><path d="m7.5 10.5 4.5 4.5 4.5-4.5"/><path d="M4.5 19.5h15"/>',
    "phone": '<rect x="6.5" y="2.5" width="11" height="19" rx="2.5"/><path d="M10.5 18h3"/>',
    "bell": '<path d="M6 16.5V11a6 6 0 0 1 12 0v5.5l1.5 2h-15l1.5-2Z"/><path d="M10 21a2.2 2.2 0 0 0 4 0"/>',
    "link": '<path d="M10 7.5H7.5a4.5 4.5 0 0 0 0 9H10"/><path d="M14 7.5h2.5a4.5 4.5 0 0 1 0 9H14"/><path d="M8.5 12h7"/>',
    "filter": '<path d="M3.5 5h17L14 13v5.5l-4 2V13L3.5 5Z"/>',
    "users": '<circle cx="9" cy="8.5" r="3.5"/><path d="M2.5 20a6.5 6.5 0 0 1 13 0"/>'
             '<path d="M15.5 5.3a3.5 3.5 0 0 1 0 6.4"/><path d="M18 14.2a6.5 6.5 0 0 1 3.5 5.8"/>',
    "menu": '<path d="M4 7h16M4 12h16M4 17h16"/>',
    "back": '<path d="M15 5l-7 7 7 7"/>',
    "copy": '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 0 1 2-2h9"/>',
    "qr": '<rect x="4" y="4" width="6" height="6" rx="1"/><rect x="14" y="4" width="6" height="6" rx="1"/>'
          '<rect x="4" y="14" width="6" height="6" rx="1"/><path d="M14 14h2v2h-2zM18 18h2v2h-2zM14 18h2M18 14h2"/>',
    "flask": '<path d="M9 3.5h6M10 3.5v5.5l-5 9a2 2 0 0 0 1.7 3h10.6a2 2 0 0 0 1.7-3l-5-9V3.5"/><path d="M7.5 15h9"/>',
    "picks": '<rect x="4" y="4" width="16" height="16" rx="4"/><path d="M8.5 12l2.5 2.5 4.5-5"/>',
    "keyboard": '<rect x="3" y="6" width="18" height="12" rx="2"/><path d="M7 10h.01M11 10h.01M15 10h.01M7 14h10"/>',
    "heart": '<path d="M12 19.5s-7.5-4.4-7.5-10A4.2 4.2 0 0 1 12 7a4.2 4.2 0 0 1 7.5 2.5c0 5.6-7.5 10-7.5 10Z"/>',
    "undo": '<path d="M9 7 4.5 11.5 9 16"/><path d="M5 11.5h9.5a5 5 0 0 1 0 10H12"/>',
    "dot": '<circle cx="12" cy="12" r="3"/>',
    "logout": '<path d="M9.5 20.5h-3a2 2 0 0 1-2-2v-13a2 2 0 0 1 2-2h3"/><path d="M10 12h10.5"/><path d="m16.5 8 4 4-4 4"/>',
    # 多账号与平台使用者
    "idcard": '<rect x="3" y="5" width="18" height="14" rx="2.5"/><circle cx="9" cy="11" r="2.2"/>'
              '<path d="M5.6 16.2a3.6 3.6 0 0 1 6.8 0"/><path d="M14.5 10h4M14.5 13.5h3"/>',
    "ticket": '<path d="M4 7.5A1.5 1.5 0 0 1 5.5 6h13A1.5 1.5 0 0 1 20 7.5V10a2 2 0 0 0 0 4v2.5a1.5 1.5 0 0 1-1.5 1.5h-13A1.5 1.5 0 0 1 4 16.5V14a2 2 0 0 0 0-4Z"/>'
              '<path d="M14 6.5v2M14 11v2M14 15.5v2"/>',
    "unlink": '<path d="M10 7.5H7.5a4.5 4.5 0 0 0-1.6 8.7"/><path d="M14 7.5h2.5a4.5 4.5 0 0 1 1.6 8.7"/><path d="M8.5 12h1.5M14 12h1.5"/>'
              '<path d="M4 4l16 16"/>',
    "swap": '<path d="M5 8h13"/><path d="m14.5 4.5 3.5 3.5-3.5 3.5"/><path d="M19 16H6"/><path d="m9.5 12.5-3.5 3.5 3.5 3.5"/>',
    # 账号管理页改版：卡片和表格行的「⋯」更多操作
    "more": '<circle cx="5.5" cy="12" r="1.2"/><circle cx="12" cy="12" r="1.2"/><circle cx="18.5" cy="12" r="1.2"/>',
}


def symbols() -> str:
    seen: dict[str, str] = {}
    html = (HERE / "b-symbols.html").read_text(encoding="utf-8")      # 设计稿里的图标（公开版不带 mockups 目录）
    for m in re.finditer(r'<symbol id="([^"]+)"[^>]*>.*?</symbol>', html, re.S):
        seen.setdefault(m.group(1), " ".join(m.group(0).split()))
    for name, inner in EXTRA_ICONS.items():
        seen.setdefault("i-" + name, f'<symbol id="i-{name}" viewBox="0 0 24 24">{inner}</symbol>')
    return "\n".join(seen.values())


def main() -> None:
    css = (HERE / "b-base.css").read_text(encoding="utf-8") + (HERE / "ui-extra.css").read_text(encoding="utf-8")
    head = "/* 视频号评论助手 —— 界面样式。基础部分来自翡翠设计稿（design/mockups/b-*.html），后半部分是平台功能页。 */\n"
    (UI / "app.css").write_text(head + css, encoding="utf-8", newline="\n")
    page = (HERE / "index.template.html").read_text(encoding="utf-8").replace("<!--SPRITE-->", symbols())
    (UI / "index.html").write_text(page, encoding="utf-8", newline="\n")
    print("app.css", len(css), "index.html", len(page))


if __name__ == "__main__":
    main()
