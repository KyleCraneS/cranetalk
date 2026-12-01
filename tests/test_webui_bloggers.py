"""「评论博主」页面的静态检查：导航、VIEWS.bloggers、生成物与源文件一致、几个不能丢的写法。"""
import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WEBUI = ROOT / "sph_reply" / "webui"
DESIGN = ROOT / "design"


def build_module():
    spec = importlib.util.spec_from_file_location("build_ui", DESIGN / "build_ui.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_nav_item_is_in_template_and_generated_page_after_accounts():
    for path in (DESIGN / "index.template.html", WEBUI / "index.html"):
        text = read(path)
        assert '<a href="#/bloggers" data-view="bloggers">' in text, path
        assert "<span>评论博主</span>" in text
        assert text.index('data-view="accounts"') < text.index('data-view="bloggers"') < text.index('data-view="posts"')


def test_view_is_defined_and_cleans_up_after_itself():
    pages = read(WEBUI / "pages.js")
    assert "VIEWS.bloggers = {" in pages
    view = pages[pages.index("VIEWS.bloggers = {"):]
    assert "title: '评论博主'" in view and "unmount()" in view
    assert "clearInterval" in view or "clearTimeout" in view          # 定时器在 unmount 里清掉
    assert "document.hidden" in view                                  # 页面不可见时不刷新
    assert "/bloggers/overview" in view and "/blog-comments" in view
    assert "还没有配置 AI，评论会等配置好后再写" in view
    for step in ("下载小助手", "准备环境.cmd", "配对.cmd", "启动小助手.cmd"):      # 配对弹窗的四步说明
        assert step in view


def test_add_blogger_drops_a_found_blogger_when_the_computer_changes():
    pages = read(WEBUI / "pages.js")
    add = pages[pages.index("  addBlogger(button) {"):pages.index("  // ---- 评论队列 ----")]
    assert "pc.addEventListener('change'" in add
    change = add[add.index("pc.addEventListener('change'"):][:600]
    for part in ("picked = null", "confirm.disabled = true", "token++", "clearTimeout"):
        assert part in change, part


def test_sent_comment_with_a_reason_shows_it():
    pages = read(WEBUI / "pages.js")
    row = pages[pages.index("  commentRow(c) {"):pages.index("  async afterAction()")]
    assert "c.status === 'sent' && c.reason" in row            # 已发出、没核对到（改了说法，旧评论显示时换成新说法）
    assert "c.reason === BL_UNVERIFIED_OLD ? BL_UNVERIFIED : c.reason" in row
    assert "retry" in row and "c.status === 'failed' && !gone" in row   # 重发按钮仍只给失败的


def test_generated_files_match_the_sources():
    mod = build_module()
    css = read(DESIGN / "b-base.css") + read(DESIGN / "ui-extra.css")
    assert read(WEBUI / "app.css").endswith(css), "app.css 过期：跑 design/build_ui.py"
    page = read(DESIGN / "index.template.html").replace("<!--SPRITE-->", mod.symbols())
    assert read(WEBUI / "index.html") == page, "index.html 过期：跑 design/build_ui.py"


def test_styles_use_the_bl_prefix_and_no_literal_colours():
    css = read(DESIGN / "ui-extra.css")
    block = css[css.index("/* ---- 评论博主 ---- */"):]
    block = block[:block.index("/* ---- end 评论博主 ---- */")]
    assert ".bl-" in block
    for sel in re.findall(r"(?m)^([.#][^{]+)\{", block):
        assert ".bl-" in sel or "bloggers-page" in sel, sel
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(", block)


# ---- 最终审查修正 ----

def _block(pages: str, start: str, end: str) -> str:
    return pages[pages.index(start):pages.index(end)]


def test_retry_after_risk_asks_to_confirm():
    pages = read(WEBUI / "pages.js")
    assert "const BL_RISK = '风控：';" in pages
    retry = pages[pages.index("  async retry(c, button) {"):]
    retry = retry[:retry.index("\n  },")]
    assert "startsWith(BL_RISK)" in retry
    assert "这条评论报了风控，微信那边可能已经有这条评论，确认没发出再重发" in retry
    assert "confirmed = true" in retry


def test_blogger_on_a_removed_computer_can_move_even_with_one_left():
    pages = read(WEBUI / "pages.js")
    edit = _block(pages, "  editBlogger(b, button) {", "  // ---- 添加博主")
    assert "pcs.length > 1 || !pcs.some(x => x.id === b.helper_id)" in edit


def test_add_blogger_toast_says_review_first():
    """新博主默认不自动发送：提示说评论先进「待确认」，想自动发去列表里打开。"""
    pages = read(WEBUI / "pages.js")
    add = _block(pages, "  addBlogger(button) {", "  // ---- 评论队列 ----")
    assert "默认自动发送" not in add
    assert "先放进「待确认」" in add and "打开「自动发送」" in add
    assert "auto_send" not in add                                       # 对话框不传，用后端默认（不自动发）


def test_pairing_steps_start_helper_first_and_open_a_comment_area():
    pages = read(WEBUI / "pages.js")
    show = _block(pages, "  showCode(r, name, button) {", "  pairProgress() {")
    assert "保持打开。'" not in show                                      # 旧的第 4 步
    for part in ("小助手启动后再打开", "关掉重开", "任意一个视频的评论区", "「自动评论」"):
        assert part in show, part


def test_guide_uses_the_page_wording():
    guide = read(ROOT / "docs" / "小助手使用说明.md")
    pages = read(WEBUI / "pages.js")
    for word in ("「评论博主」", "已配对成功", "「在线」", "「移除」", "「自动评论」", "「添加当前打开的博主」", "「待确认」",
                 "评论区", "还没有打开过视频评论区的窗口"):
        assert word in guide, word
    for word in ("已配对成功", "'在线'", "'移除'", "'自动评论'", "'添加当前打开的博主'", "'待确认'"):
        assert word in pages, word
    for stale in ("已连接", "移除电脑", "可能需要刷新", "「博主」页面"):
        assert stale not in guide, stale
    assert guide.index("启动小助手.cmd") < guide.index("打开视频号")      # 先启动小助手，再打开视频号


# ---- 开通自动评论步骤条 ----

def test_onboarding_bar_renders_all_eight_steps_from_overview():
    js = read(WEBUI / "pages.js")
    view = js[js.index("VIEWS.bloggers = {"):]
    assert "renderOnboarding" in view and "this.data.onboarding" in view
    assert "'/downloads/' +" in js or '"/downloads/" +' in js
    assert "暂未提供，请联系管理员" in js and "自动评论已开通" in view
    assert "this.obEl" in view and "aria-current" in view and "aria-expanded" in view
    assert "有新版小助手" in view and "'下载微信 ' + d.version" in view and "4.1.13" not in view
    assert "关掉自动更新（自动升级）" in js
    assert "s.reason === 'wrong_version'" in view and "s.reason === 'old_helper'" in view
    assert "BL_WX_OLD" not in js and "startsWith(" not in view[view.index("obStepBody"):view.index("renderOnboarding() {")]
    assert "第一步：添加电脑" not in js and "还没有添加电脑" in js
    assert view.count("setInterval") == 1                                  # 不加新的轮询


def test_onboarding_bar_sits_above_the_computers_card_and_keeps_focus():
    js = read(WEBUI / "pages.js")
    view = js[js.index("VIEWS.bloggers = {"):]
    mount = view[:view.index("  unmount() {")]
    assert mount.index("this.aiEl, this.pfEl, this.obEl, this.hcEl,") > 0      # 平台分页在步骤条上面，步骤条在电脑卡片上面
    shell = _block(js, "  renderPfShell() {", "  setPf(key) {")
    assert "this.obEl.hidden = pf !== 'wechat';" in shell and "'我的电脑'" in shell
    render = _block(js, "  renderOnboarding() {", "  // ---- 电脑 ----")
    assert "keepFocus(this.obEl" in render and "withFk(" in render


def test_pair_modal_offers_download_and_prepare_step():
    js = read(WEBUI / "pages.js")
    assert "向管理员要小助手安装包" not in js
    assert "准备环境.cmd" in js and "检查环境.cmd" not in js
    show = _block(js, "  showCode(r, name, button) {", "  pairProgress() {")
    assert "this.dlLink('helper'" in show                       # 下载链接来自 this.data.downloads
    assert show.index("下载小助手") < show.index("配对.cmd") < show.index("准备环境.cmd") < show.index("启动小助手.cmd")


def test_update_callout_download_goes_through_dllink_even_when_missing():
    js = read(WEBUI / "pages.js")
    render = js[js.index("  renderOnboarding() {"):js.index("  // ---- 电脑 ----")]
    upd = render[render.index("const upd ="):render.index("const steps =")]
    assert "this.dlLink('helper'" in upd and "this.dlItem('helper') ?" not in upd      # 没有下载项时 dlLink 自己写「暂未提供」


def test_download_step_offers_add_computer_and_the_pair_hint():
    """步骤条当前步是「下载」时（pair 永远到不了），同一步里要有「添加电脑」按钮。"""
    js = read(WEBUI / "pages.js")
    body = _block(js, "  obStepBody(ob, s) {", "  renderOnboarding() {")
    start = body.index("s.key === 'download'")
    branch = body[start:body.index("else if (s.key", start)]
    assert "this.dlLink('helper'" in branch and "ob-add-pc" in branch and "this.addPc(e.currentTarget)" in branch
    assert "kind: 'primary sm'" in branch and "icon: 'plus'" in branch


def test_download_link_has_no_download_attribute_and_no_span_wrapper():
    js = read(WEBUI / "pages.js")
    link = _block(js, "  dlLink(key, text, fk, kind, direct) {", "  obStepBody(ob, s) {")
    assert "download: ''" not in link and "download:" not in link        # 出错时让页面直接显示，不静默存成文件
    assert "h('span', {text: text(d)})" not in link
    assert "icon('download'), text(d)" in link


def test_pair_modal_first_step_reads_well_when_download_is_missing():
    js = read(WEBUI / "pages.js")
    show = _block(js, "  showCode(r, name, button) {", "  pairProgress() {")
    assert "this.dlItem('helper') ?" in show                           # 缺失时不拼出「请联系管理员，解压到…」


def test_onboarding_only_auto_opens_when_a_step_fails():
    """已开通后，只有出现 ✗ 才自动展开；单纯离线（○）不展开。"""
    js = read(WEBUI / "pages.js")
    render = _block(js, "  renderOnboarding() {", "  // ---- 电脑 ----")
    assert "this.obOpen = !ob.all_done" not in render
    assert "s.state === 'fail'" in render and "this.obSeenDone" in render and "this.obWasFail" in render
    assert "hasFail && !this.obWasFail" in render


def test_onboarding_button_rules_are_one_selector_group():
    css = read(DESIGN / "ui-extra.css")
    assert css.count("white-space:normal;text-align:left}") == 1
    assert ".bl-ob .bl-step .btn,.bl-ob-b .callout .btn,.bl-upd .btn{" in css      # 含非当前步骤里常驻的下载微信按钮


def test_guide_uninstall_order_and_upgrade_section():
    guide = read(ROOT / "docs" / "小助手使用说明.md")
    un = guide[guide.index("## 卸载"):]
    assert un.index("关掉") < un.index("移除") < un.index("卸载证书.cmd") < un.index("删除解压出来的文件夹")   # 先卸证书，再删文件夹
    up = guide[guide.index("## 升级小助手"):guide.index("## 常见问题")]
    assert up.index("关掉旧的") < up.index("解压") < up.index("启动小助手.cmd") < up.index("关掉重新打开")
    assert "不用重新配对" in up and "%LOCALAPPDATA%" in up
    assert "**开始。**" not in guide and "按下面 6 到 10 步" in guide        # 「开始」过渡条并进上一步


def test_wechat_step_offers_download_when_wechat_not_running():
    """没检测到电脑微信在运行（可能根本没装）时，第 5 步也要给「下载微信」，并说明先装 4.1.x。"""
    js = read(WEBUI / "pages.js")
    view = js[js.index("VIEWS.bloggers = {"):]
    body = view[view.index("obStepBody(ob, s) {"):view.index("renderOnboarding() {")]
    wx = body[body.index("s.key === 'wechat'"):body.index("s.key === 'auto'")]
    assert "s.reason === 'not_running'" in wx and "s.reason === 'wrong_version'" in wx
    assert wx.count("this.wxDl(") == 1                                       # 两种原因共用同一个按钮
    dl = view[view.index("wxDl(kind) {"):]
    dl = dl[:dl.index("\n  },")]
    assert dl.count("this.dlLink('wechat'") == 1 and "'ob-dl-wx'" in dl
    assert "BL_WX_NOTE" in wx and "BL_WX_GET" in wx
    note = js[js.index("const BL_WX_GET = '"):]
    note = note[:note.index("\n")]
    assert "关掉自动更新（自动升级）" in note and "4.1.13" not in note


def test_wechat_download_stays_on_step5_in_every_state():
    """。
    第 5 步是当前步骤时按钮不再只在没通过时给；不是当前步骤（还没走到、已经通过）时也给，用浅色按钮；清单里没有微信就不占位。"""
    js = read(WEBUI / "pages.js")
    view = js[js.index("VIEWS.bloggers = {"):]
    body = view[view.index("obStepBody(ob, s) {"):view.index("renderOnboarding() {")]
    wx = body[body.index("s.key === 'wechat'"):body.index("s.key === 'auto'")]
    head = wx[:wx.index("{")]
    assert "s.state" not in head and "s.reason" not in head                  # 进入分支不看状态
    assert "if (need || this.dlItem('wechat')) acts.push(this.wxDl());" in wx   # 通过/没走到也给；清单没有微信时只在需要装时说「暂未提供」
    ob = view[view.index("renderOnboarding() {"):]
    steps = ob[ob.index("ob.steps.map("):ob.index("const body = h(")]
    assert "s.key === 'wechat' && this.dlItem('wechat') ? this.wxDl('tint')" in steps
    dlk = view[view.index("dlLink(key, text, fk, kind, direct) {"):]
    dlk = dlk[:dlk.index("\n  },")]
    assert "'btn btn--' + (kind || 'primary') + ' btn--sm'" in dlk


def test_keep_focus_does_not_scroll_the_page():
    """。每 10 秒重画后把焦点还给刚点过的分页按钮，
    不带 preventScroll 的 focus 会把页面滚回那个按钮。重画后还焦点不能滚动页面。"""
    core = read(WEBUI / "core.js")
    fn = core[core.index("function keepFocus(container, render) {"):]
    fn = fn[:fn.index("\n}")]
    assert "again.focus({preventScroll: true})" in fn
    assert "again.focus()" not in fn


def test_wechat_get_note_covers_installed_new_and_none():
    """三种人读了都知道怎么做：已装 4.1.x 的直接打开登录；装着新版的先卸载（和 BL_WX_NOTE 一致）；没装的下载安装。
    服务器提示已经写了「请打开电脑微信并登录」，说明里不再重复「再打开微信登录」。"""
    js = read(WEBUI / "pages.js")
    note = js[js.index("const BL_WX_GET = '"):]
    note = note[:note.index("\n")]
    assert "打开登录就行" in note and "卸载" in note and "下载安装" in note
    assert "再打开微信登录" not in note


# ---- 读懂视频再评论：素材标签、摘要、小助手位置 ----

def test_queue_shows_material_and_summary():
    js = read(WEBUI / "pages.js")
    assert "AI 看到的内容" in js and "只有文案" in js and "material_used" in js and "背景音乐" in js
    assert "正在读视频" in js and "material_note" in js and "画面" in js and "评论区" in js


def test_pc_card_hints_update_for_material():
    js = read(WEBUI / "pages.js")
    assert "更新小助手后，AI 会先看视频再写评论" in js and "material_cap" in js


def test_helper_download_asks_where_it_is_when_a_computer_exists():
    js = read(WEBUI / "pages.js")
    for word in ("你已经下载过小助手", "仍然下载", "知道了", "启动小助手.cmd", "install_dir", "旧版小助手没有报告位置"):
        assert word in js, word
    link = _block(js, "  dlLink(key, text, fk, kind, direct) {", "  obStepBody(ob, s) {")
    assert "helperWhere" in link                                   # 所有下载小助手按钮都走 dlLink，一处拦截
    where = js[js.index("  helperWhere("):]
    where = where[:where.index("\n  },")]
    assert "innerHTML" not in where and "this.data.helpers" in where
    assert "status === 'active'" in where                          # 只算已配对的电脑
    assert "x.owner_id === meId()" in where                        # m1：管理员看得到全站电脑，只列自己名下的


def _material_label_src(js: str) -> str:
    """pages.js 里的顶层函数 materialLabel（到下一行顶格的 } 为止）。"""
    start = js.index("function materialLabel(c) {")
    return js[start:js.index("\n}\n", start) + 2]


def test_material_label_reads_comment_status_not_only_material_status():
    """I-1：补栏位时素材状态默认是 wait，旧评论、h5 小助手、平台不读视频时都一直停在 wait。
    material_used 只在 ready／fallback 时拿来出标签（M5）。还没写稿的评论在素材没定时不显示素材那一行
    （commentRow 把关，阶段徽章已经说了在读），所以 materialLabel 里不再有「正在读视频…」（M-14）。"""
    js = read(WEBUI / "pages.js")
    fn = _material_label_src(js)
    assert "正在读视频" not in fn
    guard = _block(js, "  commentRow(c) {", "  /** 这条评论用了哪些素材")
    assert "stage && c.material_status !== 'ready' && c.material_status !== 'fallback' ? null : this.materialRow(c)" in guard
    row = js[js.index("  materialRow(c) {"):]
    row = row[:row.index("\n  },")]
    assert "materialLabel(c)" in row and "正在读视频" not in row             # 出标签只有 materialLabel 一处


MATERIAL_LABEL_CASES = [
    # (评论状态, 素材状态, material_used, 应显示)
    ("drafted", "wait", "", "只有文案"),                 # 旧评论、h5 小助手、平台不读视频
    ("approved", "wait", "", "只有文案"),
    ("sent", "busy", "", "只有文案"),                    # 等满 6 小时先写了稿，素材还在收
    ("failed", "wait", "", "只有文案"),
    ("flagged", "busy", "", "只有文案"),
    ("drafted", "uploaded", "frames,comments", "评论区"),   # uploaded 时 used 是小助手报的：只信热评（已在库里）
    ("drafted", "uploaded", "frames,audio", "只有文案"),
    ("pending", "ready", "frames", "画面"),
    ("drafted", "ready", "frames,audio,comments", "画面 · 语音 · 评论区"),
    ("drafted", "ready", "images,music", "图片 · 背景音乐"),
    ("drafted", "ready", "", "只有文案"),
    ("drafted", "fallback", "cover,comments", "封面 · 评论区"),
    ("sent", "fallback", "comments", "评论区"),
    ("failed", "fallback", "", "只有文案"),
    ("drafted", "", "", None),                          # 视频行不在（LEFT JOIN 落空）：不写
]


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node：只做上面的静态检查")
def test_material_label_behaviour_in_node():
    """在 node 里直接跑 materialLabel：按评论状态 + 素材状态出标签。"""
    script = r"""
const vm = require('vm');
const box = {};
vm.createContext(box);
vm.runInContext(process.argv[1] + '\n;this.out = materialLabel;', box);
const cases = JSON.parse(process.argv[2]);
process.stdout.write(JSON.stringify(cases.map(([status, st, used]) =>
  box.out({status, material_status: st, material_used: used, material_note: ''}) ?? null)));
"""
    fn = _material_label_src(read(WEBUI / "pages.js"))
    r = subprocess.run(["node", "-e", script, fn, json.dumps([c[:3] for c in MATERIAL_LABEL_CASES])],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout)
    assert [(c[0], c[1], c[2], g) for c, g in zip(MATERIAL_LABEL_CASES, got)] == \
        [(c[0], c[1], c[2], c[3]) for c in MATERIAL_LABEL_CASES]


# ---- 处理进度、分页按流程排、撤回（真机反馈）----

def _view(js: str) -> str:
    return js[js.index("VIEWS.bloggers = {"):]


def test_queue_tabs_follow_the_flow_and_default_to_todo():
    js = read(WEBUI / "pages.js")
    tabs = js[js.index("const BL_TABS = ["):]
    tabs = tabs[:tabs.index("];") + 2]
    keys = re.findall(r"\['(\w+)', '([^']+)', \[([^\]]*)\]", tabs)
    assert [(k, label) for k, label, _ in keys] == [
        ("doing", "处理中"), ("todo", "待确认"), ("queue", "排队发送"), ("sent", "已发出"), ("failed", "失败与未确认")]
    statuses = {k: re.findall(r"'(\w+)'", st) for k, _, st in keys}
    assert statuses == {"doing": ["pending"], "todo": ["drafted", "flagged"], "queue": ["approved", "sending"],
                        "sent": ["sent"], "failed": ["failed"]}
    mount = _view(js)[:_view(js).index("  unmount() {")]
    assert "this.tab = 'todo';" in mount                                 # 默认仍打开「待确认」


def test_tabs_show_counts_for_processing_and_queue():
    js = read(WEBUI / "pages.js")
    render = _block(js, "  renderTabs() {", "  renderQueue() {")
    assert "doing: c.pending" in render and "(c.approved || 0) + (c.sending || 0)" in render
    assert "sent: c.sent || 0" in render                                 # 「已发出」也有数字
    assert "h('b', {class: n ? tone : ''" in render                      # 和收件箱的分页数量同一种写法；0 不上色
    assert "num[key] ? h('b'" not in render                              # 是 0 也显示（每个分页都看得到数字）
    assert "const c = this.data && this.data.counts;" in render and "num ? h('b'" in render   # 总览没回来先不显示，不闪「0」
    assert "const BL_TABS" in js and "['sent', '已发出', ['sent'], 'n-jade']" in js   # 和收件箱「已回复」同色


def test_progress_line_sits_above_the_tabs_and_uses_backend_progress():
    js = read(WEBUI / "pages.js")
    view = _view(js)
    mount = view[:view.index("  unmount() {")]
    assert "'评论队列'" in mount and "this.progEl, this.tabsEl, this.qEl" in mount   # 卡片标题之下、分页之上
    assert "blProgressLine(this.data.progress" in view
    assert "next_scan_at" in js[js.index("function blProgressLine("):]


def test_processing_rows_show_stage_and_hint():
    js = read(WEBUI / "pages.js")
    row = _block(js, "  commentRow(c) {", "  /** 这条评论用了哪些素材")
    assert "c.status === 'pending'" in row and "blStage(c, now)" in row and "c.stage_hint" in row
    assert "innerHTML" not in _view(js)


def test_queue_tab_explains_the_limits_and_offers_unapprove():
    js = read(WEBUI / "pages.js")
    queue = _block(js, "  renderQueue() {", "  commentRow(c) {")
    assert "this.tab === 'queue'" in queue and "blQueueNote(" in queue
    row = _block(js, "  commentRow(c) {", "  /** 这条评论用了哪些素材")
    assert "c.status === 'approved'" in row and "btn('撤回'" in row and "fk + 'undo'" in row
    assert "withFk(btn('撤回'" in row
    un = js[js.index("  async unapprove(c, button) {"):]
    un = un[:un.index("\n  },")]
    assert "'/unapprove'" in un and "e.status === 409" in un and "afterAction()" in un


def test_todo_empty_points_to_processing():
    js = read(WEBUI / "pages.js")
    queue = _block(js, "  renderQueue() {", "  commentRow(c) {")
    assert "blTodoEmpty(this.data && this.data.progress)" in queue
    assert "this.setTab('doing')" in queue and "withFk(btn('查看处理中'" in queue


def test_overview_redraws_the_empty_todo_list():
    """审查 M-6：总览回来后，「待确认」为空就重画空状态（提示和按钮跟着总览，不等下一次 10 秒刷新）。"""
    js = read(WEBUI / "pages.js")
    load = js[js.index("  async loadOverview(quiet) {"):]
    load = load[:load.index("\n  },")]
    assert "this.tab === 'todo' && !this.comments.length" in load and "this.renderQueue()" in load


def test_blogger_table_counts_unsent_not_todo():
    """审查 I-2：博主表格那一列数的是还没发出的（pending+drafted+flagged+approved），不叫「待确认」。"""
    js = read(WEBUI / "pages.js")
    render = js[js.index("  renderBloggers() {"):]
    render = render[:render.index("  popMenu(")]
    assert "['博主', this.pf === 'wechat' ? '评论用的电脑' : '评论用的账号', '自动发送', '跳过已评论', '上次查看', '未发出', '操作']" in render   # 加「跳过已评论」
    assert "'待确认'" not in render and "String(b.waiting)" in render


def test_queue_and_sent_pills_use_the_tab_names():
    """审查 M-1：本页「排队发送」里 approved 叫「排队发送」、「已发出」里 sent 叫「已发出」；共用的 STATUS 不动。"""
    js = read(WEBUI / "pages.js")
    assert _line(js, "const BL_STATUS = {") == (
        "const BL_STATUS = {approved: ['wait', 'clock', '排队发送'], sent: ['ok', 'check', '已发出']};\n")
    row = _block(js, "  commentRow(c) {", "  /** 这条评论用了哪些素材")
    assert "BL_STATUS[c.status] ? pill(...BL_STATUS[c.status]) : statusPill(c.status)" in row
    core = read(WEBUI / "core.js")
    assert "approved: {label: '等待发送', kind: 'wait', icon: 'clock'}" in core      # 收件箱照旧
    assert "sent: {label: '已回复', kind: 'ok', icon: 'check'}" in core


def test_pc_card_not_ready_says_one_step_left():
    """审查 M-2：电脑卡片没就绪时和处理中、小助手控制台同一个说法「还差一步」，不借用「已暂停」。"""
    js = read(WEBUI / "pages.js")
    auto = js[js.index("  autoRow(x, name, fk, now) {"):]
    auto = auto[:auto.index("\n  },")]
    assert "pill('wait', 'alert', '还差一步：' + bad.label)" in auto and "'已暂停：'" not in auto


def test_queued_rows_show_why_not_sent():
    """审查 M-15：「排队发送」里已批准的评论显示后端算好的 send_hint（为什么还没发），和处理中的 stage_hint 同一种写法。"""
    js = read(WEBUI / "pages.js")
    row = _block(js, "  commentRow(c) {", "  /** 这条评论用了哪些素材")
    assert "const hint = stage ? c.stage_hint : c.status !== 'approved' ? ''" in row
    # 已要求立即发送的，没被挡住说「约 20 秒内发出」，被挡住就把原因接在后面
    assert ": urgent ? (c.send_hint ? '已要求立即发送，但现在发不了：' + c.send_hint" in row and ": c.send_hint;" in row
    assert "hint ? h('p', {class: 'bl-hint', text: hint}) : null" in row


TODO_CASES = [
    (None, ""),
    ({"total": 0, "stages": {}}, ""),
    ({"total": 4, "stages": {"read_wait": 1, "read_busy": 1, "ai_look": 1, "writing": 1}},
     "AI 正在处理 4 条视频，写好后会出现在这里。"),
    ({"total": 6, "stages": {"read_wait": 2, "writing": 1, "blogger_off": 3}},
     "AI 正在处理 3 条视频，写好后会出现在这里。另有 3 条暂时停着。"),
    ({"total": 15, "stages": {"blogger_off": 15, "read_wait": 0}},
     "有 15 条评论还没写好，暂时停着，到「处理中」看原因。"),
]


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node：只做上面的静态检查")
def test_todo_empty_text_in_node():
    """审查 I-1、M-7：在走的（四个往前走的阶段）才算「AI 正在处理」，卡住的另说；句子都以「。」结尾。"""
    js = read(WEBUI / "pages.js")
    src = _line(js, "const BL_STAGE_GROUPS = [") + _top_src(js, "function blTodoEmpty(")
    got = _run_node(src, "blTodoEmpty", [[p] for p, _ in TODO_CASES])
    assert got == [want for _, want in TODO_CASES]


def test_blogger_foot_says_review_mode_is_only_for_own_replies():
    js = read(WEBUI / "pages.js")
    render = js[js.index("  renderBloggers() {"):]
    render = render[:render.index("  popMenu(")]
    assert "「自动发送」打开后，AI 写好的评论不用你确认，到时间就会发出。" in render
    assert "顶部的「我确认后发」只管你自己视频号的评论回复。" in render
    assert "「跳过已评论」打开后，按微信去重：电脑上现在登录的这个微信评论过的视频不再评论" in render     #
    assert "换了微信想把前一个微信评论过的视频再评一遍，删掉博主再加回来。" in render


def _top_src(js: str, head: str) -> str:
    """pages.js 里顶格写的一段（函数或常量），到下一行顶格的 } 或 }; 为止。"""
    start = js.index(head)
    end = js.index("\n}", start)
    return js[start:js.index("\n", end + 1) + 1]


def _line(js: str, head: str) -> str:
    """pages.js 里顶格写的一行常量。"""
    start = js.index(head)
    return js[start:js.index("\n", start) + 1]


def _run_node(src: str, expr: str, cases):
    script = r"""
const vm = require('vm');
const box = {fmtTime: (ts, now) => '@' + ts};
vm.createContext(box);
vm.runInContext(process.argv[1] + '\n;this.out = ' + process.argv[2] + ';', box);
const cases = JSON.parse(process.argv[3]);
process.stdout.write(JSON.stringify(cases.map(args => box.out(...args))));
"""
    r = subprocess.run(["node", "-e", script, src, expr, json.dumps(cases)],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


NOW = 1_800_000_000
PROGRESS_CASES = [
    (None, "没有正在处理的视频"),
    ({"total": 0, "stages": {}, "next_scan_at": None}, "没有正在处理的视频"),          # 没有电脑会去看的博主
    ({"total": 0, "stages": {}}, "没有正在处理的视频"),
    ({"total": 0, "stages": {}, "next_scan_at": 0}, "没有正在处理的视频 · 博主主页到时间了，等小助手来看"),  # 从没看过
    ({"total": 0, "stages": {}, "next_scan_at": NOW + 600}, f"没有正在处理的视频 · 下次看主页约 @{NOW + 600}"),
    ({"total": 0, "stages": {}, "next_scan_at": NOW - 5}, "没有正在处理的视频 · 博主主页到时间了，等小助手来看"),
    ({"total": 5, "stages": {"read_wait": 3, "read_busy": 1, "ai_look": 0, "writing": 1}, "next_scan_at": 0},
     "处理中 5 条：等小助手读 3 · 正在读 1 · AI 看视频 0 · 写评论 1"),
    ({"total": 7, "stages": {"read_wait": 3, "read_busy": 1, "writing": 1, "pc_offline": 2}, "next_scan_at": 0},
     "处理中 7 条：等小助手读 3 · 正在读 1 · AI 看视频 0 · 写评论 1 · 暂时停着 2"),
]


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node：只做上面的静态检查")
def test_progress_line_in_node():
    js = read(WEBUI / "pages.js")
    src = _line(js, "const BL_STAGE_GROUPS = [") + _top_src(js, "function blProgressLine(")
    got = _run_node(src, "blProgressLine", [[p, NOW] for p, _ in PROGRESS_CASES])
    assert got == [want for _, want in PROGRESS_CASES]


LIMITS = {"per_day": 20, "per_hour": 6, "gap_min_sec": 180, "gap_max_sec": 600}
OLD_LIMITS = {**LIMITS, "quiet_start": 22, "quiet_end": 8}                  # 之前的后端还会回静默时段
TAIL = "等不及可以点「立即发送」；还没被小助手领走的可以「撤回」，退回待确认再改。"
GENERIC = "这些评论已经确认，会按电脑的限额慢慢发出（每天和每小时都有上限、两条之间隔一段时间）。" + TAIL
QUEUE_NOTE_CASES = [
    ([{"status": "active", "limits": LIMITS}],
     "这些评论已经确认，会按电脑的限额慢慢发出（每天最多 20 条、每小时最多 6 条、两条之间隔 3–10 分钟）。" + TAIL),
    ([{"status": "active", "limits": LIMITS}, {"status": "pending", "limits": {**LIMITS, "per_hour": 9}}],
     "这些评论已经确认，会按电脑的限额慢慢发出（每天最多 20 条、每小时最多 6 条、两条之间隔 3–10 分钟）。" + TAIL),
    ([{"status": "active", "limits": LIMITS}, {"status": "active", "limits": {**LIMITS, "per_hour": 9}}], GENERIC),
    ([{"status": "active", "limits": LIMITS}, {"status": "active", "limits": {**LIMITS, "per_day": 30}}], GENERIC),
    ([], GENERIC),
    ([{"status": "active", "limits": OLD_LIMITS}],                          # 静默时段不再写进说明，也不影响「都一样」
     "这些评论已经确认，会按电脑的限额慢慢发出（每天最多 20 条、每小时最多 6 条、两条之间隔 3–10 分钟）。" + TAIL),
    ([{"status": "active", "limits": OLD_LIMITS}, {"status": "active", "limits": {**OLD_LIMITS, "quiet_start": 0}}],
     "这些评论已经确认，会按电脑的限额慢慢发出（每天最多 20 条、每小时最多 6 条、两条之间隔 3–10 分钟）。" + TAIL),
    ([{"status": "active", "limits": {**LIMITS, "gap_min_sec": 60, "gap_max_sec": 90}}],
     "这些评论已经确认，会按电脑的限额慢慢发出（每天最多 20 条、每小时最多 6 条、两条之间隔 60–90 秒）。" + TAIL),
    ([{"status": "active", "limits": {**LIMITS, "gap_min_sec": 20, "gap_max_sec": 20}}],
     "这些评论已经确认，会按电脑的限额慢慢发出（每天最多 20 条、每小时最多 6 条、两条之间隔 20 秒）。" + TAIL),
    ([{"status": "active", "limits": {**LIMITS, "gap_min_sec": 300, "gap_max_sec": 300}}],
     "这些评论已经确认，会按电脑的限额慢慢发出（每天最多 20 条、每小时最多 6 条、两条之间隔 5 分钟）。" + TAIL),
    ([{"status": "active", "limits": {**LIMITS, "gap_min_sec": 0, "gap_max_sec": 86400}}],        # 超过 1 小时换成「小时」
     "这些评论已经确认，会按电脑的限额慢慢发出（每天最多 20 条、每小时最多 6 条、两条之间隔 0–24 小时）。" + TAIL),
    ([{"status": "active", "limits": {**LIMITS, "gap_min_sec": 3600, "gap_max_sec": 3600}}],
     "这些评论已经确认，会按电脑的限额慢慢发出（每天最多 20 条、每小时最多 6 条、两条之间隔 60 分钟）。" + TAIL),
    ([{"status": "active", "limits": {**LIMITS, "gap_min_sec": 5400, "gap_max_sec": 7200}}],
     "这些评论已经确认，会按电脑的限额慢慢发出（每天最多 20 条、每小时最多 6 条、两条之间隔 90–120 分钟）。" + TAIL),
    ([{"status": "active", "limits": {**LIMITS, "gap_min_sec": 7200, "gap_max_sec": 10800}}],
     "这些评论已经确认，会按电脑的限额慢慢发出（每天最多 20 条、每小时最多 6 条、两条之间隔 2–3 小时）。" + TAIL),
]


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node：只做上面的静态检查")
def test_queue_note_in_node():
    src = _top_src(read(WEBUI / "pages.js"), "function blQueueNote(")
    got = _run_node(src, "blQueueNote", [[hs] for hs, _ in QUEUE_NOTE_CASES])
    assert got == [want for _, want in QUEUE_NOTE_CASES]


STAGE_CASES = [
    ({"stage": "read_wait"}, ["wait", "等小助手读视频", ""]),
    ({"stage": "read_busy", "material_at": NOW - 185}, ["wait", "小助手正在读视频", "已读 3 分钟"]),
    ({"stage": "read_busy", "material_at": NOW - 20}, ["wait", "小助手正在读视频", "刚开始读"]),
    ({"stage": "ai_look"}, ["wait", "AI 正在看视频", ""]),
    ({"stage": "writing"}, ["wait", "AI 正在写评论", ""]),
    ({"stage": "pc_offline"}, ["human", "电脑离线", ""]),
    ({"stage": "ai_quota"}, ["mute", "AI 次数用完", ""]),
    ({"stage": "read_off"}, ["human", "不会读视频", ""]),
    ({"stage": "没见过的"}, ["mute", "正在处理", ""]),
]


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node：只做上面的静态检查")
def test_stage_label_in_node():
    js = read(WEBUI / "pages.js")
    src = _top_src(js, "const BL_STAGE = {") + _top_src(js, "function blStage(")
    got = _run_node(src, "(c, now) => { const s = blStage(c, now); return [s.kind, s.label, s.time]; }",
                    [[c, NOW] for c, _ in STAGE_CASES])
    assert got == [want for _, want in STAGE_CASES]


def test_every_backend_stage_has_a_label():
    from sph_reply.blogger_service import PROGRESS_STAGES, STAGES
    js = read(WEBUI / "pages.js")
    table = _top_src(js, "const BL_STAGE = {")
    for key in STAGES:
        assert f"  {key}: [" in table, key
    groups = _line(js, "const BL_STAGE_GROUPS = [")
    assert re.findall(r"\['(\w+)'", groups) == list(PROGRESS_STAGES)


# ---- 字数不算标点、立即发送、限额、取消静默时段、主页旧视频 ----

def _from(js: str, start: str, end: str) -> str:
    """从 start 到它后面第一个 end（_block 的 end 从文件开头找，别的页面有同名方法时会找错）。"""
    i = js.index(start)
    return js[i:js.index(end, i)]


CHAR_CASES = [
    "今天天气真好！", "Hello, world!", "Hello world", "好看👍", "👨\u200d👩\u200d👧", "❤\ufe0f", "葛\U000E0100",
    "《好书》【推荐】…——·～~", "“引号”‘单引’（括号）、；：？", "a-b_c", "100%", "$5 + 3 = 8", "全角\u3000空格",
    "\t\n换行\r\n", "", "~～", "!?,.;:'\"()[]-", "^`|<>", "做早餐这步我也想学，真的太实用了！！！",
]


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node：只做上面的静态检查")
def test_comment_chars_same_rule_front_and_back():
    """字数不算标点：前端 blChars 和后端 generator.comment_chars 对同一批字符串算出一样的数。"""
    from sph_reply.generator import comment_chars
    js = read(WEBUI / "pages.js")
    src = _line(js, "const BL_UNCOUNTED = ") + _top_src(js, "function blChars(")
    got = _run_node(src, "blChars", [[s] for s in CHAR_CASES])
    want = [comment_chars(s) for s in CHAR_CASES]
    assert got == want
    assert want[:7] == [6, 10, 10, 3, 3, 1, 1]                        # emoji 按码点算，零宽连接符、变体选择符不算
    assert want[7:11] == [4, 6, 3, 3] and want[14:18] == [0, 0, 0, 5]


def test_constants_match_backend():
    from sph_reply.blogger_service import (BACKLOG_ALL, BACKLOG_DEFAULT, BACKLOG_MAX, LIMIT_MAX, SEND_NOW_POLL, STAGES,
                                           UNVERIFIED_REASON)
    js = read(WEBUI / "pages.js")
    assert f"const BL_INT_MAX = {LIMIT_MAX};" in js                      # 只为存得下数据库，页面不显示
    assert "const BL_CAP" not in js and "BL_NOW_GAP" not in js           # 没有上下限了；立即发送的间隔由后端给
    assert f"const BL_NOW_POLL = {SEND_NOW_POLL};" in js
    fields = js[js.index("const BL_LIMIT_FIELDS = ["):]
    fields = fields[:fields.index("\n];")]
    assert "quiet" not in fields and "静默" not in fields                # 限额弹窗没有静默时段
    # 四栏下面是建议值，不是范围；最小值 1 / 1 / 0 / 0，没有最大值
    # 后面加了两栏（每小时最多 AI 次数、每小时最多读视频），它们的单独检查在 test_blogger_m18
    assert [m.group(1) for m in re.finditer(r"'(建议[^']*)'", fields)] == [
        "建议 20 条以内", "建议 6 条以内", "建议 180 秒以上", "建议 600 秒；不能比最短间隔短",
        "建议 30 次以内；看一个视频、写一条评论各算 1 次", "建议 60 个以内"]
    assert re.findall(r"^  \['(\w+)', '[^']*', '[^']*', '[^']*', (\d+)\],$", fields, re.M) == [
        ("per_day", "1"), ("per_hour", "1"), ("gap_min_sec", "0"), ("gap_max_sec", "0"),
        ("ai_per_hour", "1"), ("material_per_hour", "1")]
    assert "const BL_LIMIT_WARN = '超过建议值越多，越容易被微信限制评论，严重时影响整个微信号。" in js
    assert f"const BL_UNVERIFIED = '{UNVERIFIED_REASON}';" in js
    assert f"const BL_BACKLOG = {{def: {BACKLOG_DEFAULT}, all: {BACKLOG_ALL}, max: {BACKLOG_MAX}}};" in js
    stage = _top_src(js, "const BL_STAGE = {")
    assert "quiet" not in stage and "静默" not in stage
    assert set(re.findall(r"^  (\w+): \[", stage, re.M)) <= set(STAGES)    # 没有后端已经不用的阶段


def test_queue_top_has_limits_entry_and_send_all():
    js = read(WEBUI / "pages.js")
    render = _block(js, "  renderQueue() {", "  /** 「排队发送」顶部")
    assert "this.tab === 'queue' ? this.queueTop(rows) : this.tab === 'failed' ? this.failedTop(rows) : null" in render
    top = _from(js, "  queueTop(rows) {", "  commentRow(c) {")
    assert "withFk(btn('改限额', {kind: 'ghost sm', icon: 'sliders'" in top and "'bl-q-lim')" in top
    assert "live.length === 1 ? this.editLimits(live[0], e.currentTarget)" in top      # 一台电脑：直接打开它的限额
    assert "到「我的电脑」里点那台电脑的「限额」'" in top and "到上面那个账号的卡片里点「限额」', 'info')" in top                       # 多台：说去哪里改
    # 只算还没要求、现在发得了的（和行内按钮一样看 send_hint）；一条都发不了时禁用、title 写原因（MU-1）
    assert "const fresh = rows.filter(c => c.status === 'approved' && !c.send_now_at);" in top
    assert "const can = fresh.filter(c => !c.send_hint), stuck = fresh.length - can.length;" in top
    assert ("withFk(btn('全部立即发送', {kind: 'tint sm', icon: 'send', count: can.length || undefined, "
            "disabled: !can.length,") in top and "'bl-now-all')" in top
    assert "title: why || '不等平时的间隔，一条接一条发出'" in top and "'这些评论现在都发不了（原因见各条）'" in top
    assert "this.sendNowAll(e.currentTarget, can.map(c => c.id), stuck, blMinGap(can))" in top
    assert "h('div', {class: 'bl-q-top'}, h('p', {class: 'bl-hint bl-q-note'" in top
    send_all = _from(js, "  async sendNowAll(button, ids, stuck, gap) {", "  async skip(c, button) {")
    assert "confirmBox('把 ' + n + ' 条排队的评论立即发出？'" in send_all and "'全部立即发送')" in send_all
    assert "(gap > 0 ? '每两条之间至少隔 ' + gap + ' 秒，' : '')" in send_all and "每天上限照旧" in send_all
    assert "api('POST', '/blog-comments/send-now', {ids})" in send_all
    assert "'另有 ' + stuck + ' 条现在发不了（原因见各条），这次不安排'" in send_all
    assert "(skipped ? skipped + '。' : '')" in send_all and "(skipped ? '；' + skipped : '')" in send_all
    assert "App.isAdmin() ? '包括所有成员排队的评论。' : ''" in send_all


def test_comment_row_send_now_and_char_counter():
    js = read(WEBUI / "pages.js")
    row = _block(js, "  commentRow(c) {", "  /** 这条评论用了哪些素材")
    assert ("if (!urgent) acts.push(withFk(btn('立即发送', {kind: 'primary sm', icon: 'send', "
            "aria: '立即发送：' + c.blogger_nickname, disabled: !!c.send_hint,") in row
    assert "title: c.send_hint || (ahead ? '不等平时的间隔，排在已要求立即发送的 ' + ahead + ' 条后面" in row
    assert ": '不等平时的间隔，约 ' + BL_NOW_POLL + ' 秒内发出')" in row and "fk + 'now')" in row
    assert "'，每条至少隔 ' + c.now_gap + ' 秒'" in row                    # 间隔是后端给的这台电脑的值
    assert row.index("btn('立即发送'") < row.index("btn('撤回'")
    # 已要求的：按后端领取顺序排名次（MU-2），说明、徽章同一句
    assert "const rank = urgent && !c.send_hint ? (this.nowRanks && this.nowRanks.get(c.id)) || 1 : 0;" in row
    assert "const nowText = rank ? blNowText(rank, c.helper_busy, c.now_gap) : '';" in row
    assert "c.send_hint ? '已要求立即发送，但现在发不了：' + c.send_hint : nowText" in row
    assert "rank ? pill('wait', 'send', rank > 1 ? '第 ' + rank + ' 条' : '马上发', nowText) : null" in row
    render = _block(js, "  renderQueue() {", "  /** 「排队发送」顶部")
    assert "this.nowRanks = blNowRanks(rows);" in render
    # 待确认的编辑框：实时显示「N / 50 字（标点不算）」，超了变警示色（收件箱 cp-count / is-over 的写法）
    assert "maxlength: '400'" in row and "maxlength: '200'" not in row
    assert "h('span', {class: 'cp-count bl-len', id: 'bl-len-' + c.id})" in row
    assert "'aria-describedby': count.id" in row
    assert "blChars(text.value.trim())" in row and "n + ' / ' + max + ' 字（标点不算）'" in row
    assert "count.classList.toggle('is-over', !!max && n > max)" in row
    assert "h('div', {class: 'bl-edit-w'}, text, count)" in row
    load = _from(js, "  async loadComments(quiet) {", "  setTab(key) {")
    assert "maxLen = got.length ? got[0].max_len : 0" in load and "this.maxLen = maxLen" in load
    send = _from(js, "  async sendNow(c, button) {", "  async sendNowAll(")
    assert "api('POST', '/blog-comments/' + c.id + '/send-now')" in send and "e.status === 409" in send
    assert "toast(k ? '已安排立即发送：' + blNowText(k, row.helper_busy, row.now_gap)" in send        # 单条提示照名次说


NOW_ROWS = [
    # 电脑 1：b 先要求；a、c 同时要求，视频新的（c）先发；d 发不了（有 send_hint）不排；e 没要求
    {"id": 1, "helper_id": 1, "status": "approved", "send_now_at": 200, "published_at": 50, "send_hint": ""},
    {"id": 2, "helper_id": 1, "status": "approved", "send_now_at": 100, "published_at": 10, "send_hint": ""},
    {"id": 3, "helper_id": 1, "status": "approved", "send_now_at": 200, "published_at": 90, "send_hint": ""},
    {"id": 4, "helper_id": 1, "status": "approved", "send_now_at": 50, "published_at": 99,
     "send_hint": "博主已暂停，恢复后才发"},
    {"id": 5, "helper_id": 1, "status": "approved", "send_now_at": 0, "published_at": 99, "send_hint": ""},
    # 电脑 2：自己从 1 排起；同一时间同一发布时间按 id
    {"id": 7, "helper_id": 2, "status": "approved", "send_now_at": 300, "published_at": 5, "send_hint": ""},
    {"id": 6, "helper_id": 2, "status": "approved", "send_now_at": 300, "published_at": 5, "send_hint": ""},
    {"id": 8, "helper_id": 2, "status": "sending", "send_now_at": 0, "published_at": 5, "send_hint": ""},
]


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node：只做上面的静态检查")
def test_send_now_rank_and_text_in_node():
    """名次照后端 approved_for_helper 的顺序：send_now_at 早的先，同时要求的视频新的先，再按 id；每台电脑各排各的。"""
    js = read(WEBUI / "pages.js")
    src = _top_src(js, "function blNowRanks(")
    got = _run_node(src, "(rows) => Object.fromEntries(blNowRanks(rows))", [[NOW_ROWS]])
    assert got == [{"2": 1, "3": 2, "1": 3, "6": 1, "7": 2}]
    src = _line(js, "const BL_NOW_POLL = ") + _top_src(js, "function blNowText(")
    assert _run_node(src, "blNowText", [[1, False, 20], [3, False, 20], [1, True, 20], [2, True, 20],
                                         [3, False, 5], [2, False, 0], [3, True, 0], [1, False, 0]]) == [
        "马上发 · 约 20 秒内发出",
        "立即发送第 3 条 · 前面还有 2 条，每条至少隔 20 秒",
        "马上发 · 小助手忙完手上的事就发",
        "立即发送第 2 条 · 前面还有 1 条，每条至少隔 20 秒 · 小助手忙完手上的事就发",
        "立即发送第 3 条 · 前面还有 2 条，每条至少隔 5 秒",                 # 最短间隔设成 5 秒：按 5 秒说
        "立即发送第 2 条 · 前面还有 1 条",                                  # 0 秒：不提间隔，不写「至少隔 0 秒」
        "立即发送第 3 条 · 前面还有 2 条 · 小助手忙完手上的事就发",
        "马上发 · 约 20 秒内发出"]
    src = _top_src(js, "function blMinGap(")
    rows = [[{"now_gap": 20}, {"now_gap": 5}], [{"now_gap": 20}], [], [{"now_gap": 0}, {"now_gap": 20}], [{}]]
    assert _run_node(src, "blMinGap", [[r] for r in rows]) == [5, 20, 0, 0, 0]       # 多台电脑取最小：「至少」对每台都成立


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node：只做上面的静态检查")
def test_limit_dialog_checks_ranges_like_the_backend():
    """限额弹窗只查逻辑上必需的（每天、每小时 >= 1，最短间隔 >= 0，最长不比最短短，不超过 2,000,000,000），
    说法、顺序和后端 PATCH /api/helpers 一样，错误标到那一栏。"""
    from sph_reply.blogger_service import LIMIT_MAX
    js = read(WEBUI / "pages.js")
    src = _line(js, "const BL_INT_MAX = ") + _top_src(js, "function blLimitError(")
    ok = {"per_day": 20, "per_hour": 6, "gap_min_sec": 180, "gap_max_sec": 600}
    big = LIMIT_MAX + 1
    cases = [ok, {**ok, "per_day": 0}, {**ok, "per_day": -3}, {**ok, "per_hour": 0}, {**ok, "gap_min_sec": -1},
             {**ok, "gap_min_sec": 300, "gap_max_sec": 200}, {**ok, "gap_max_sec": 100},
             {**ok, "per_day": big}, {**ok, "per_hour": big}, {**ok, "gap_min_sec": big, "gap_max_sec": big},
             {**ok, "gap_max_sec": big},
             # 通过：没有上限、没有 20 秒下限
             {"per_day": 500, "per_hour": 120, "gap_min_sec": 0, "gap_max_sec": 3600},
             {"per_day": 1, "per_hour": 1, "gap_min_sec": 0, "gap_max_sec": 0},
             {"per_day": LIMIT_MAX, "per_hour": LIMIT_MAX, "gap_min_sec": LIMIT_MAX, "gap_max_sec": LIMIT_MAX},
             {**ok, "gap_min_sec": 5, "gap_max_sec": 5},
             # 几处同时有错：先查每天、每小时、最短间隔的下限，再查太大，最后比长短（后端同一个顺序）
             {"per_day": big, "per_hour": 0, "gap_min_sec": 0, "gap_max_sec": 0},
             {"per_day": 1, "per_hour": 1, "gap_min_sec": big, "gap_max_sec": 0}]
    new_keys = {"ai_per_hour": 30, "material_per_hour": 60}                    # 的两栏：这里都填正常值，只看原来的四栏
    assert _run_node(src, "blLimitError", [[{**new_keys, **c}] for c in cases]) == [
        None, ["per_day", "每天最多评论至少 1 条"], ["per_day", "每天最多评论至少 1 条"],
        ["per_hour", "每小时最多评论至少 1 条"], ["gap_min_sec", "两条评论的最短间隔不能小于 0 秒"],
        ["gap_max_sec", "最长间隔不能比最短间隔短"], ["gap_max_sec", "最长间隔不能比最短间隔短"],
        ["per_day", "数字太大"], ["per_hour", "数字太大"], ["gap_min_sec", "数字太大"], ["gap_max_sec", "数字太大"],
        None, None, None, None,
        ["per_hour", "每小时最多评论至少 1 条"], ["gap_min_sec", "数字太大"]]
    web = read(ROOT / "sph_reply" / "blogger_web.py")
    for text in ('"每天最多评论至少 1 条"', '"每小时最多评论至少 1 条"', '"两条评论的最短间隔不能小于 0 秒"', '"数字太大"',
                 '"最长间隔不能比最短间隔短"'):
        assert text in web                                                       # 后端还是这几句
    dialog = _from(js, "  editLimits(x, button) {", "  // ---- 博主 ----")
    assert "min: String(min)," in dialog and "max:" not in dialog.replace("maxlength", "")   # 数字框没有 max
    assert "BL_LIMIT_FIELDS.map(([key, label, unit, hint, min]) =>" in dialog
    assert "const bad = blLimitError(body);" in dialog and "formError(form, bad[1], inputs[bad[0]])" in dialog
    # 警示句在四栏下面、按钮上面：用已有的 callout 样式，不新造
    assert "form.append(grid, h('div', {class: 'callout callout--amber'}, icon('alert'), h('p', {text: blLimitWarn(x.kind)})));" in dialog


def test_edit_dialog_title_says_settings():
    js = read(WEBUI / "pages.js")
    edit = _from(js, "  editBlogger(b, button) {", "  /** 「主页上已有的视频」")
    assert "modal({title: '「' + nick + '」的设置', icon: 'edit'" in edit                #  MU-8


def test_backlog_field_in_add_and_edit_dialogs():
    from sph_reply.blogger_web import BAD_BACKLOG
    js = read(WEBUI / "pages.js")
    field = _from(js, "  backlogField(form, value) {", "  // ---- 添加博主")
    assert "h('fieldset', {class: 'field bl-set'" in field and "h('legend', {class: 'lbl', text: '主页上已有的视频'})" in field
    assert "radio('recent', '评论最近', !all)" in field and "radio('all', '全部', all)" in field
    assert "h('span', {class: 'unit bl-unit'}, input, h('span', {text: '条'}))" in field
    assert "旧视频越多，读视频和写评论排队越久，每天还受「每天最多」上限限制。" in field
    assert "'「主页上已有的视频」要填 1 到 ' + BL_BACKLOG.max + ' 条，或者选「全部」'" in field
    assert BAD_BACKLOG == "「主页上已有的视频」要填 1 到 500 条，或者选「全部」"           # 前后端同一句
    add = _from(js, "  addBlogger(button) {", "  // ---- 评论队列 ----")
    assert "this.backlogField(form, BL_BACKLOG.def)" in add and "nickname: picked.nickname, backlog}" in add
    assert "form.append(h('div', {}, find), result, bk.node)" in add
    assert "find.setAttribute('data-focus', '')" in add                     # 打开时焦点不落进条数框
    edit = _from(js, "  editBlogger(b, button) {", "  /** 「主页上已有的视频」")
    assert "this.backlogField(form, b.backlog)" in edit and "if (backlog !== b.backlog) body.backlog = backlog" in edit
    render = _from(js, "  renderBloggers() {", "  popMenu(")
    assert "h('small', {text: blBacklogText(b.backlog)" in render


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node：只做上面的静态检查")
def test_backlog_text_in_node():
    js = read(WEBUI / "pages.js")
    src = _line(js, "const BL_BACKLOG = ") + _top_src(js, "function blBacklogText(")
    assert _run_node(src, "blBacklogText", [[20], [-1], [500], [1]]) == [
        "已有视频：20 条", "已有视频：全部", "已有视频：500 条", "已有视频：1 条"]


# ---- 失败分页的「全部重发」 ----

def test_failed_top_has_retry_all_only_on_the_failed_tab():
    js = read(WEBUI / "pages.js")
    render = _block(js, "  renderQueue() {", "  /** 「排队发送」顶部")
    assert ("const top = this.tab === 'queue' ? this.queueTop(rows) : this.tab === 'failed' ? this.failedTop(rows) : null;"
            in render)
    top = _from(js, "  failedTop(rows) {", "  commentRow(c) {")
    assert "h('div', {class: 'bl-q-top'}, h('p', {class: 'bl-hint bl-q-note', text: " in top
    assert "结果未确认、报了风控的可能已经发出，要逐条确认后再重发；读不到视频没发出的，换上新版小助手后会自动重新读视频再写。" in top
    assert ("withFk(btn('全部重发', {kind: 'tint sm', icon: 'sync', title: '把失败的评论重新排队，按' + this.pfUnit() + '的限额慢慢发出', "
            "onclick: e => this.retryAll(e.currentTarget)}), 'bl-retry-all')") in top
    assert "count:" not in top and "disabled" not in top                  # 哪些能重发由后端判断
    assert "failedTop" not in _from(js, "  queueTop(rows) {", "  failedTop(rows) {")


def test_retry_all_asks_dry_run_then_confirms_then_posts():
    js = read(WEBUI / "pages.js")
    fn = _from(js, "  async retryAll(button) {", "  async skip(c, button) {")
    dry = fn.index("{dry_run: true, platform: this.pf}")
    confirm = fn.index("confirmBox('把 ' + n + ' 条失败的评论重新排队？'")
    real = fn.index("api('POST', '/blog-comments/retry-all', {platform: this.pf})")
    assert dry < confirm < real
    assert "toast('没有可以重发的评论：' + " in fn and "'info')" in fn
    assert "'会按' + this.pfUnit() + '的限额慢慢发出，不插队。'" in fn and "'全部重发')" in fn
    assert "App.isAdmin() ? '包括所有成员失败的评论。' : ''" in fn
    assert "'另有 ' + dry.unconfirmed + ' 条结果未确认或报了风控，可能已经发出，要逐条确认后重发'" in fn
    assert "'另有 ' + dry.blind + ' 条读不到视频没发出，换上新版小助手后会自动重新读视频再写'" in fn
    assert "'已把 ' + r.count + ' 条失败的评论重新排队'" in fn
    assert "await this.afterAction()" in fn
    # 确认框不在 busy 里弹（按钮不处于忙的状态）
    assert fn.index("confirmBox(") > fn.index("{dry_run: true, platform: this.pf}")
    assert fn.count("busy(") == 2
    first_busy_end = fn.index(chr(10), fn.index("busy("))       # 第一个 busy 只有 dry_run 一行
    assert fn.index("confirmBox(") > first_busy_end


def test_retry_uses_returned_status_for_the_toast():
    """比例 100 博主的失败一级评论重发：后端退回重写（status 'pending'），页面不能说「已重新排队」；
    全部重发有 rewritten 时也要说一句，只有改回重写的也不能说「没有可以重发的评论」。"""
    js = read(WEBUI / "pages.js")
    retry = js[js.index("  async retry(c, button) {"):]
    retry = retry[:retry.index("\n  },")]
    assert "r = await api('POST', '/blog-comments/' + c.id + '/retry', {confirm: confirmed})" in retry
    assert "r = await api('POST', '/blog-comments/' + c.id + '/retry', {confirm: true})" in retry
    assert "toast(blRetryToast(r))" in retry and "toast('已重新排队')" not in retry
    fn = _from(js, "  async retryAll(button) {", "  async skip(c, button) {")
    assert "if (!dry.count && !dry.rewritten) {" in fn
    assert "blRewriteNote(dry.rewritten)" in fn and "blRewriteNote(r.rewritten)" in fn


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node：只做上面的静态检查")
def test_retry_toast_texts_in_node():
    js = read(WEBUI / "pages.js")
    src = _line(js, "const BL_REWRITE = ") + _top_src(js, "function blRetryToast(") + _top_src(js, "function blRewriteNote(")
    assert _run_node(src, "blRetryToast", [[{"id": 1, "status": "pending", "rewritten": True}],
                                           [{"id": 1, "status": "approved"}], [{"id": 1, "status": "skipped"}],
                                           [None]]) == [
        "这个博主只回复别人的评论，这条改成重新写回复", "已重新排队", "这条评论改成重新写回复时出错，已跳过", "已重新排队"]
    assert _run_node(src, "blRewriteNote", [[0], [3], [None]]) == [
        "", "3 条的博主只回复别人的评论，改成重新写回复", ""]


# ---- 回复热评：队列卡片显示回复对象（-5） ----

def test_queue_card_shows_reply_target_above_the_comment():
    js = read(WEBUI / "pages.js")
    css = read(DESIGN / "ui-extra.css")
    assert "function blReplyLine(" in js
    fn = js[js.index("function blReplyLine("):]
    fn = fn[:fn.index("\n}\n")]
    assert "c.kind !== 'reply'" in fn and "c.reply_nickname" in fn and "'回复 @' + c.reply_nickname + '：'" in fn
    assert "slice(0, 40) + '…'" in fn and "title:" in fn and "clip bl-c-re" in fn
    card = js[js.index("class: 'bl-c-t'"):]
    card = card[:card.index("this.summaryBox(c, fk)")]
    # 在「视频：」那行（bl-c-h 头）之后、评论文字（编辑框或 bl-c-p）之前，四个分页同一处
    assert card.index("'视频：'") < card.index("blReplyLine(c)") < card.index("class: 'bl-c-p'")
    assert ".bl-c-re{" in css and "var(--fs-cap)" in css[css.index(".bl-c-re{"):css.index(".bl-c-re{") + 120]


def test_reply_fields_reach_the_comment_list_api():
    store = read(ROOT / "sph_reply" / "blogger_store.py")
    web = read(ROOT / "sph_reply" / "blogger_web.py")
    sql = store[store.index("def list_comments("):]
    sql = sql[:sql.index("def pending_groups(")]
    assert "c.reply_nickname" in sql and "c.reply_content" in sql
    assert '"kind": r["kind"]' in web and '"reply_nickname": r["reply_nickname"] or ""' in web
    assert '"reply_content": r["reply_content"] or ""' in web


def test_reply_line_behaviour_in_node():
    node = shutil.which("node")
    if not node:
        pytest.skip("没有 node")
    js = read(WEBUI / "pages.js")
    fn = js[js.index("function blReplyLine("):]
    fn = fn[:fn.index("\n}\n") + 3]
    code = ("const h = (t, a, ...k) => ({t, a, k});\n" + fn + "\n"
            "const long = '字'.repeat(50);\n"
            "console.log(JSON.stringify([blReplyLine({kind: 'comment', reply_nickname: 'a', reply_content: 'b'}),"
            " blReplyLine({kind: 'reply', reply_nickname: '', reply_content: 'b'}),"
            " blReplyLine({kind: 'reply', reply_nickname: '小明', reply_content: '好看'}),"
            " blReplyLine({kind: 'reply', reply_nickname: '小明', reply_content: long})]));")
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, encoding="utf-8", check=True).stdout
    a, b, c, d = json.loads(out)
    assert a is None and b is None
    assert c["a"]["text"] == "回复 @小明：好看" and c["a"]["title"] == "回复 @小明：好看"
    assert d["a"]["text"] == "回复 @小明：" + "字" * 40 + "…" and d["a"]["title"].endswith("字" * 50)


def test_after_action_focus_does_not_scroll_the_page():
    """MU-4：操作后把焦点还给列表里第一个按钮，不带 preventScroll 会把页面滚回列表顶部。pages.js 里三处都要带。"""
    pages = read(WEBUI / "pages.js")
    assert "first.focus()" not in pages
    assert pages.count("first.focus({preventScroll: true})") == 3


# ---- 回复比例、门槛、人数、间隔 ----

REPLY_FIELDS = [
    ("reply_share", "回复别人评论的比例", "%", "其余发一级评论；100% 就是只回复，不发一级评论"),
    ("reply_threshold", "评论超过几条才按比例回复", "条", "其余发一级评论；填 0 就是所有视频；比例 100% 时不看这一项"),
    ("reply_people", "每个视频回复几个人", "人", "每条回给不同的人，人不够就有几个回几个"),
    ("reply_gap_minutes", "同一个视频两条回复至少隔", "分钟", "填 0 就只按这台电脑平常的发送间隔"),
]


def test_edit_dialog_has_four_reply_fields():
    js = read(WEBUI / "pages.js")
    edit = _from(js, "  editBlogger(b, button) {", "  /** 「主页上已有的视频」")
    fields = _from(js, "  replyFields(form, b) {", "  // ---- 添加博主")
    assert "this.replyFields(form, b)" in edit
    for key, label, unit, hint in REPLY_FIELDS:
        assert f"'{key}'" in fields
        for text in (label, unit, hint):
            assert text in js, text
    assert "h('span', {class: 'unit'}, input, h('span', {text: unit}))" in fields      # 同「限额」对话框的写法
    assert "class: 'input num'" in fields and "class: 'hint'" in fields
    assert "Object.assign(body, reply)" in edit and "rf.read()" in edit
    for key, *_ in REPLY_FIELDS:
        assert key in fields
    for sentence in ("「回复别人评论的比例」", "「评论超过几条」", "「每个视频回复几个人」", "「同一个视频两条回复的间隔」"):
        assert sentence in fields                                        # 后端报错按字段名把焦点放回输入框
    assert "已保存，' + r.rewritten + ' 条还没发出的评论改成回复重写" in edit
    render = _from(js, "  renderBloggers() {", "  popMenu(")
    assert "blReplyText(b)" in render


@pytest.mark.skipif(shutil.which("node") is None, reason="没有 node：只做上面的静态检查")
def test_reply_text_in_node():
    js = read(WEBUI / "pages.js")
    src = _line(js, "const BL_REPLY_DEF = ") + _top_src(js, "function blReplyText(")
    base = {"reply_share": 50, "reply_threshold": 20, "reply_people": 1, "reply_gap_minutes": 10}
    cases = [
        [{**base, "reply_share": 0}],
        [{**base, "reply_share": 100, "reply_people": 3}],
        [base],
        [{**base, "reply_hint": "有 2 条评论还在等回复"}],
        [{**base, "reply_share": 0, "reply_hint": "提示"}],
        [{}],
    ]
    assert _run_node(src, "blReplyText", cases) == [
        "只发一级评论",
        "只回复别人的评论：每个视频 3 人，两条隔 10 分钟",
        "评论超过 20 条的视频 50% 回复别人，每个视频 1 人",
        "评论超过 20 条的视频 50% 回复别人，每个视频 1 人；有 2 条评论还在等回复",
        "只发一级评论；提示",
        "评论超过 20 条的视频 50% 回复别人，每个视频 1 人",              # 旧后端没这几个字段：按默认值
    ]


def test_reply_fields_has_scan_and_follow():
    js = read(WEBUI / "pages.js")
    fields = _from(js, "  replyFields(form, b) {", "  // ---- 添加博主")
    assert ("['scan_minutes', '看主页间隔', '分钟', '最短 15 分钟；越短越容易被微信限制。每台电脑每天最多看 200 次主页', 15, 1440, "
            "'「看主页间隔」要填 15 到 1440 的整数']") in fields
    assert ("['follow_hours', '新视频跟进时长', '小时', '视频发布后这么久内，评论多了就回去补回复；填 0 不跟进；只在回复比例 100% 时有效', 0, 72, "
            "'「新视频跟进时长」要填 0 到 72 的整数']") in fields
    assert "follow_hours: 2" in _line(js, "const BL_REPLY_DEF = ")
    assert "scan_minutes_default" in fields          # 没单独设过：输入框显示平台值，没改就不发送
