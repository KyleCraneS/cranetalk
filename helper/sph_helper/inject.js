/* 视频号页面里的小助手脚本。
 * 只经页面自己的 WeixinJSBridge 调接口；不用动态求值，不模拟点击、键盘和鼠标。
 * probe 模式没有任务循环、不会收到命令，脚本只做被动记录；读写动作只在 run 模式由平台任务触发。 */
(function () {
  "use strict";
  if (window.__sph_loaded) return;
  window.__sph_loaded = true;
  window.__SPH_TAP__ = 1; // HTML 注入和 JS 兜底注入共用的标记，第二份什么都不做

  var PROBE_URL = "/__sph_probe__";
  var CMD_URL = "/__sph_cmd__";
  var RES_URL = "/__sph_res__";
  var POLL_MS = 2000;
  var READ_TIMEOUT_MS = 20000;              // 读接口在页面这边的超时；发评论本身不设，交给 Runner
  var BLOGGER_MAX_AGE_MS = 30 * 60 * 1000;  // 「当前打开的博主」超过 30 分钟就不算
  // 核对评论时可复用刚刷新过的视频上下文；主页缓存里记下这么久以内的作品，找视频时直接用、不发请求（h10）
  var CTX_MAX_AGE_MS = 10 * 60 * 1000;
  // 找视频（h10， 真机：434 条视频的博主，主页第 43 条以后全找不到）：在博主主页里按 last_buffer 往后翻，
  // 找到、没有下一页、翻过了这条的发布时间、读满 70 页、或总用时到了 100 秒为止（100 秒后不再开始读新的一页，
  // 正在读的一页最多再 20 秒；先读的评论详情也算在这 100 秒里），两页之间停约 1 秒。
  // 发评论 Runner 一共等 240 秒（含最多 60 秒领取窗口）：读自己身份 20 + 找视频 100 + 正在读的一页 20，给发评论本身留出时间
  var CTX_BUDGET_MS = 100 * 1000;
  var USERPAGE_MAX_PAGES = 70;
  var USERPAGE_GAP_MS = 1000;
  // 主页缓存（h10，只在内存）：扫描、找视频、读素材读到的每一页都按博主记下来——每条作品的 nonce、session_buffer、
  // 媒体信息、发布时间，每一页请求带的和返回的 last_buffer、这一页按时间排的作品里最新和最旧的发布时间。
  // 页记下 30 分钟内才拿来挑从哪一页开始找。每个博主最多 2000 条作品、200 页，最多 5 个博主，超了丢最久没用的
  var UP_PAGE_MAX_AGE_MS = 30 * 60 * 1000;
  var UP_MAX_OBJECTS = 2000;
  var UP_MAX_PAGES = 200;
  var UP_MAX_BLOGGERS = 5;
  var VERIFY_WINDOW_SEC = 600;              // 核对：评论时间在前后 10 分钟内
  // 回读核对（h8）：拿到视频上下文后先等约 3 秒再读评论区；一遍从第一页起按 last_buffer 往下翻，最多 3 页；
  // 没找到再等约 8 秒，从第一页重读一遍。等待用 setTimeout（测试里换成假时钟）。
  // 从核对开始算，超过 45 秒就不再等、不再发新的读请求；再加上正在读的一页（最多 20 秒），页面这边最坏约 65 秒。
  // 本窗口没记下刚发的这条的上下文、要重新找视频时（h10），找视频也算在这 45 秒里：从核对开始算，45 − 3 秒后
  // 不再开始读主页新的一页，再加正在读的一页，最坏约 62 秒就报错不读评论区。Runner 的 VERIFY_TIMEOUT 按这个留够（含 60 秒领取窗口）
  var VERIFY_FIRST_WAIT_MS = 3 * 1000;
  var VERIFY_RETRY_WAIT_MS = 8 * 1000;
  var VERIFY_MAX_PAGES = 3;
  var VERIFY_BUDGET_MS = 45 * 1000;
  // 扫描博主主页（h8，和平台的约定）：平台给了 max_videos 就按 last_buffer 往后翻，读到这么多条、没有下一页、
  // 或到了上限为止：最多 70 页、总共 120 秒（120 秒后不再开始读新的一页；正在读的一页最多再 20 秒）。每两页之间停约 1.5 秒
  var SCAN_MAX_PAGES = 70;
  var SCAN_BUDGET_MS = 120 * 1000;
  var SCAN_PAGE_GAP_MS = 1500;
  var BLOGGER_KEY = "__sph_blogger";        // 博主主页常在单独的窗口里，几个同源窗口经它共用
  var CGI_PATH = "/cgi-bin/micromsg-bin/";
  var CGI = { pc_finderinit: 5831, pc_finderuserpage: 6624, pc_findergetcommentdetail: 5259,
              pc_findergetcommentlist: 10753, pc_findercomment: 4062 };
  var SEARCH_BY_NAME = "按名字搜索暂不支持：请在电脑微信里打开博主主页，再在平台上点「添加当前打开的博主」";
  var NO_TEMPLATE = "还没看到视频号页面自己的请求：请在电脑微信里打开或刷新视频号页面后再试";
  var NO_BRIDGE = "页面上还没有 WeixinJSBridge：请在电脑微信里打开视频号页面";
  var NO_COMMENT_AREA = "这个窗口还没打开过视频的评论区，拿不到评论区上下文：请在电脑微信里打开一个视频的评论区后再试";
  var NO_DETAIL_TPL = "本窗口没看到页面自己的评论详情请求（打开视频详情页才有），没有读";
  var lastCmdId = "";

  function probe(kind, payload) {
    try {
      var body = JSON.stringify({ kind: kind, page: location.pathname, data: payload });
      var sent = false;
      try { sent = !!(navigator.sendBeacon && navigator.sendBeacon(PROBE_URL, body)); } catch (e) { sent = false; }
      if (!sent && typeof fetch === "function") {
        // sendBeacon 有约 64KB 上限、超限返回 false；改用普通 fetch（不能带 keepalive，上限相同）
        try {
          var origF = window.__sph_origFetch || fetch;
          var pr = origF.call(window, PROBE_URL, { method: "POST", body: body, headers: { "Content-Type": "application/json" } });
          if (pr && pr.catch) pr.catch(function () {});
        } catch (e2) { /* 忽略 */ }
      }
    } catch (e) { /* 探查失败不影响页面 */ }
  }

  function safeParse(text) {
    try { return JSON.parse(text); } catch (e) { return null; }
  }

  // ---- 纯函数：只看传入的数据，不碰页面 ----
  function str(v) { return v === null || v === undefined ? "" : String(v); }
  function num(v) { var n = Number(v); return isFinite(n) ? n : 0; }
  function toSec(v) { var n = num(v); return Math.floor(n > 1e12 ? n / 1000 : n); }
  function squash(s) { return str(s).replace(/\s+/g, ""); }   // 回读核对用：两边都去掉全部空白再比，不怕平台改空白
  function oneSpace(s) { return str(s).replace(/\s+/g, " ").trim(); }   // 热评用：连续空白压成一个空格，英文、数字不会连在一起
  function cgiName(url) { var s = str(url); return s.slice(s.lastIndexOf("/") + 1); }
  function errText(e) { return str((e && e.message) || e); }

  function retOf(v) { // none=没给；zero=0；bad=非 0；odd=不是数字
    if (v === undefined || v === null || v === "") return "none";
    var n = Number(v);
    return isNaN(n) ? "odd" : (n === 0 ? "zero" : "bad");
  }

  function serverText(res, resp) { // 服务器给的说明，原文照抄
    var parts = [], jr = res && res.jsapi_resp && typeof res.jsapi_resp === "object" ? res.jsapi_resp : null;
    if (res && res.err_msg) parts.push("err_msg=" + str(res.err_msg));
    if (jr && retOf(jr.ret) !== "none") parts.push("ret=" + str(jr.ret));
    if (jr && jr.error_msg) parts.push("error_msg=" + str(jr.error_msg));
    var br = resp && resp.BaseResponse;
    if (br && retOf(br.Ret) !== "none" && retOf(br.Ret) !== "zero") parts.push("BaseResponse.Ret=" + str(br.Ret));
    var em = br && br.ErrMsg && (typeof br.ErrMsg === "object" ? br.ErrMsg.String : br.ErrMsg);
    if (em) parts.push("ErrMsg=" + str(em));
    return parts.join("，") || "没有返回任何说明";
  }

  // 判定一次接口返回：ok=成功；rejected=服务器明确没接受；unclear=说不清（发评论时不能当作没发出）
  function judge(res) {
    if (!res || typeof res !== "object") return { status: "unclear", text: "返回内容无法解析" };
    var errMsg = str(res.err_msg);
    var jr = res.jsapi_resp && typeof res.jsapi_resp === "object" ? res.jsapi_resp : null;
    var text = serverText(res, null);
    if (/resp algo error|timeout|time out|超时/i.test(errMsg + " " + str(jr && jr.error_msg))) return { status: "unclear", text: text };
    var ret = retOf(jr && jr.ret);
    if (ret === "bad") return { status: "rejected", text: text };
    if (ret === "odd" || !errMsg) return { status: "unclear", text: text };
    if (errMsg.indexOf(":ok") < 0) return { status: "rejected", text: text };
    var resp = {}, raw = jr ? jr.resp_json : undefined;
    if (raw !== undefined && raw !== null && raw !== "") {
      resp = typeof raw === "string" ? safeParse(raw) : raw;
      if (!resp || typeof resp !== "object") return { status: "unclear", text: text + "，resp_json 无法解析" };
    }
    var br = retOf(resp.BaseResponse && resp.BaseResponse.Ret);
    if (br === "bad") return { status: "rejected", text: serverText(res, resp) };
    if (br === "odd") return { status: "unclear", text: serverText(res, resp) };
    return { status: "ok", resp: resp, text: "" };
  }

  function mapSelf(resp) { // pc_finderinit → 自己的视频号身份；wx 是个人微信号，只在页面里核对评论用，不外传
    var a = resp && Array.isArray(resp.myacct) ? resp.myacct[0] : null;
    var username = str(a && a.username) || str(resp && resp.main_finder_username);
    return username ? { username: username, nickname: str(a && a.nickname), wx: str(resp && resp.wx_username_for_h5) } : null;
  }

  function selfIds(s) { // 评论作者可能是视频号身份，也可能是个人微信身份
    var out = [];
    if (s && s.username) out.push(s.username);
    if (s && s.wx && s.wx !== s.username) out.push(s.wx);
    return out;
  }

  function mapVideos(resp, blogger) { // pc_finderuserpage → Runner 要的视频列表（只这一页）
    var list = resp && Array.isArray(resp.object) ? resp.object : [], out = [];
    for (var i = 0; i < list.length; i++) {
      var o = list[i];
      if (!o || typeof o !== "object" || num(o.deletetime) !== 0 || !str(o.id)) continue;
      if (blogger && o.username && str(o.username) !== blogger) continue;
      out.push({ object_id: str(o.id), nonce_id: str(o.object_nonce_id),
                 description: str(o.object_desc && o.object_desc.description), published_at: toSec(o.createtime),
                 comment_count: num(o.comment_count), like_count: num(o.like_count) });
    }
    return out;
  }

  function isProfileLoad(req, path) { // 博主主页自己的第一页请求；推荐流里按视频带出的作者请求不算
    if (/\/profile/.test(str(path))) return true;
    var oid = str(req && req.object_id);
    return oid === "" || oid === "0";
  }

  function mapBlogger(req, resp, now) { // 响应里的博主资料必须就是请求的这个人（req.username；finder_username 是看的人自己）
    var u = str(req && req.username), c = resp && resp.contact;
    return u && c && str(c.username) === u ? { username: u, nickname: str(c.nickname), t: now } : null;
  }

  function pickBlogger(list, now) { // 取最近一个、30 分钟内的
    var best = null;
    for (var i = 0; i < list.length; i++) {
      var b = list[i];
      if (b && b.username && now - num(b.t) <= BLOGGER_MAX_AGE_MS && (!best || num(b.t) > num(best.t))) best = b;
    }
    return best ? { username: str(best.username), nickname: str(best.nickname) } : null;
  }

  function mapObjectCtx(resp, objectId, fallbackNonce) { // pc_findergetcommentdetail → 新鲜的 nonce 和 session_buffer
    var o = resp && resp.object;
    if (!o || typeof o !== "object" || (o.id !== undefined && str(o.id) !== objectId)) return null;
    var sb = str(o.session_buffer);
    return sb ? { nonce: str(o.object_nonce_id) || fallbackNonce, sb: sb } : null;
  }

  // pc_finderuserpage 的一页 → 这条作品的 {nonce, sb, desc}；这一页没有这条就是 null（有这条但 sb 可能为空；
  // desc 是带 media 的 object_desc，没有就是 null）。真机：主页 object[] 每条都带 object_nonce_id 和 session_buffer
  function mapUserPageCtx(resp, objectId, fallbackNonce) {
    var list = resp && Array.isArray(resp.object) ? resp.object : [];
    for (var i = 0; i < list.length; i++) {
      var o = list[i];
      if (o && typeof o === "object" && str(o.id) === objectId) {
        return { nonce: str(o.object_nonce_id) || fallbackNonce, sb: str(o.session_buffer),
                 desc: hasMedia(o.object_desc) ? o.object_desc : null };
      }
    }
    return null;
  }

  // 主页一页里按发布时间排的作品最新、最旧的发布时间（秒），没有就是 0。主页按发布时间新→旧，
  // 但置顶的（sticky_time 非 0，真机样例里是很早发布的作品）排在第一页最前面，不算；别人的作品也不算
  function pageTimes(resp, u) {
    var list = resp && Array.isArray(resp.object) ? resp.object : [], newest = 0, oldest = 0;
    for (var i = 0; i < list.length; i++) {
      var o = list[i], t = o && typeof o === "object" ? toSec(o.createtime) : 0;
      if (t <= 0 || num(o.sticky_time) !== 0 || (u && o.username && str(o.username) !== u)) continue;
      if (t > newest) newest = t;
      if (!oldest || t < oldest) oldest = t;
    }
    return { newest: newest, oldest: oldest };
  }

  // 给了发布时间 pub 时从哪一页开始找。pages：缓存里这个博主记下的页（第几页 → 页），只看 30 分钟内记下、有发布时间的：
  // 1) 有一页的发布时间范围含住它（有几页就取最前的）→ 用这一页当时请求带的 last_buffer 重读这一页（拿新的 session_buffer）；
  // 2) 否则取「整页都比它新」的页里最深的一页：还有下一页就从它返回的 last_buffer 接着往后读，没有下一页就重读它看看；
  // 3) 都没有（比缓存里的都新，或缓存里只有更旧的页）→ null，从第 1 页读
  function pickStart(pages, pub, now) {
    var hold = null, newer = null;
    for (var k in pages) {
      var p = pages[k];
      if (!p || !p.oldest || now - p.t > UP_PAGE_MAX_AGE_MS) continue;
      if (p.oldest <= pub && pub <= p.newest) { if (!hold || p.n < hold.n) hold = p; }
      else if (p.oldest > pub && (!newer || p.n > newer.n)) newer = p;
    }
    if (hold) return { n: hold.n, sent: hold.sent };
    if (newer) return newer.more ? { n: newer.n + 1, sent: newer.last } : { n: newer.n, sent: newer.sent };
    return null;
  }

  // 主页还有下一页：continue_flag 非 0 并且给了 last_buffer（真机 ：continue_flag 1=还有，0=到底）。
  // sentBuffer：这一页请求里带的 last_buffer；返回的和它一样就是没翻动，也算没有下一页
  function userPageMore(resp, sentBuffer) {
    var lb = str(resp && resp.last_buffer);
    return num(resp && resp.continue_flag) !== 0 && lb !== "" && lb !== str(sentBuffer);
  }

  // 评论列表还能往下翻：down_continue_flag 非 0、给了 last_buffer，而且和这一页请求里带的不一样。
  // 真机（抓到页面自己连翻 11 页）：请求 direction=2；每页 25 条（第 2 页起也是 25，
  // 最后一页是剩下的条数）；down_continue_flag 0 = 到底，这才是到底的信号，up_continue_flag 都是 0。
  // 「返回的 last_buffer 和请求带的完全相同就停」只是防死循环的保护，比的是实际值：真机上有一页返回的
  // last_buffer 和请求的长度一样，但 down_continue_flag 仍是 1、还有评论，不能按长度判
  function listMore(resp, sentBuffer) {
    var lb = str(resp && resp.last_buffer);
    return num(resp && resp.down_continue_flag) !== 0 && lb !== "" && lb !== str(sentBuffer);
  }

  // 评论列表的一页里有没有自己刚发的那条。真机：发出的评论作者是个人微信号（wxid_ 开头），
  // 不是视频号用户名，所以作者在自己的任一身份里就算
  // sentId（h11，只有回复楼中楼的核对给）：发评论返回的 comment_id，列表里出现这个编号也算找到
  function findOwnComment(resp, ids, content, sentSec, sentId) {
    var list = resp && Array.isArray(resp.comment_info) ? resp.comment_info : [], want = squash(content);
    for (var i = 0; want && i < list.length; i++) {
      var c = list[i];
      if (c && sentId && str(c.comment_id) === sentId) return true;
      if (c && ids.indexOf(str(c.username)) >= 0 && squash(c.content) === want &&
          Math.abs(toSec(c.createtime) - sentSec) <= VERIFY_WINDOW_SEC) return true;
    }
    return false;
  }

  function baseFrom(tpl, opts, userver, requestId) { // 照页面自己的 finder_basereq 组一份新的
    var b = {};
    if (tpl.scene !== undefined) b.scene = tpl.scene;
    if (tpl.ctx_info && typeof tpl.ctx_info === "object") b.ctx_info = JSON.parse(JSON.stringify(tpl.ctx_info));
    var uv = tpl.userver_for_h5 !== undefined ? tpl.userver_for_h5 : userver;
    if (opts.userver && uv !== undefined) b.userver_for_h5 = uv;
    if (opts.rid) b.request_id = requestId;
    if (opts.expt) b.expt_flag = 1;
    return b;
  }

  // 真机：页面请求里的 finder_username 是「看的人自己」，username 才是被看的博主
  function userPageReq(base, me, u, lastBuffer) { // lastBuffer：翻页时填上一页返回的 last_buffer，第一页为空
    return { finder_basereq: base, finder_username: me, username: u, last_buffer: lastBuffer || "", need_fans_count: 0,
             object_id: "0" };
  }
  function detailReq(base, objectId, nonce, me) {
    var r = { finder_basereq: base, objectid: objectId, object_nonce_id: nonce, need_object: 1, direction: 2,
              identity_scene: 2, platform_scene: 2, pull_scene: 8, scene: 140 };
    if (me) r.finder_username = me;
    return r;
  }
  // lastBuffer：往下翻时填上一页返回的 last_buffer；第一页不带这个字段，和页面自己的第一页请求一模一样。
  // 真机抓到页面自己翻评论区：第 2 页请求 = 第 1 页请求 + 上一页返回的 last_buffer，其他字段不变
  function listReq(base, objectId, ctx, enterSession, lastBuffer) {
    base.object_base_infos = [{ session_buffer: ctx.sb }];
    var r = { finder_basereq: base, object_id: objectId, object_nonce_id: ctx.nonce, direction: 2, identity_scene: 2,
              pc_device_type: 37, enter_session_id: enterSession };
    if (lastBuffer) r.last_buffer = lastBuffer;
    return r;
  }
  // replyId（h11）：回复某条热评就多这一个字段，其余和一级评论完全相同（真机 探查：optype 0、scene 2、
  // comment_scene 0 都不变，不需要被回复人的用户名）；不带 replyId 时请求和 h10 逐字段相同
  function commentReq(base, me, objectId, ctx, content, clientId, replyId) {
    var r = { finder_basereq: base, optype: 0, clientid: clientId, scene: 2, comment_scene: 0, username: me,
              objectid: objectId, object_nonce_id: ctx.nonce, session_buffer: ctx.sb, content: content };
    if (replyId) r.reply_comment_id = replyId;
    return r;
  }
  // 某条一级评论的楼中楼（h11，真机 探查）：不带 nonce、session_buffer、enter_session_id；
  // 第一页 last_buffer 是空串，翻页填上一页返回的 last_buffer
  function threadReq(base, objectId, rootId, lastBuffer) {
    return { finder_basereq: base, pc_device_type: 37, object_id: objectId, root_comment_id: rootId,
             last_buffer: lastBuffer || "", direction: 2, identity_scene: 2 };
  }
  function threadBase() { return baseFor(["pc_findergetcommentlist"], { userver: true, rid: true }); }

  // ---- 读懂视频再评论：热评和作品媒体信息 ----
  var HOT_MAX = 20, HOT_CHARS = 100, REPLY_MAX = 10;
  // h12：带 reply_want 时多读几页评论凑回复候选——最多读 REPLY_PAGES 页，每两页之间随机停 REPLY_GAP_MIN_MS–REPLY_GAP_MAX_MS 毫秒
  var REPLY_PAGES = 20, REPLY_GAP_MIN_MS = 2000, REPLY_GAP_MAX_MS = 4000;
  var NO_MEDIA = "拿不到作品媒体信息";

  // 评论列表第一页 → 热评。只取一级评论：顶层 comment_info 里 reply_comment_id 为空或 "0" 的才算（回复嵌在
  // level_two_comment 里，也不展开）。只留文字和点赞数，评论者的用户名、昵称一个字都不带
  function mapHotComments(resp) {
    var list = resp && Array.isArray(resp.comment_info) ? resp.comment_info : [], out = [];
    for (var i = 0; i < list.length; i++) {
      var c = list[i];
      if (!c || typeof c !== "object") continue;
      var rid = str(c.reply_comment_id);
      if (rid !== "" && rid !== "0") continue;
      var text = oneSpace(c.content).slice(0, HOT_CHARS).trim();
      if (!text) continue;
      out.push({ content: text, like_count: num(c.like_count), i: i });
    }
    out.sort(function (a, b) { return b.like_count - a.like_count || a.i - b.i; });
    return out.slice(0, HOT_MAX).map(function (c) { return { content: c.content, like_count: c.like_count }; });
  }

  // 评论列表一页 → 回复候选（平台写稿时从里面挑一条热评去回复）。和热评一样只取一级评论；作者是自己任一身份
  // （视频号、个人微信，同 findOwnComment 用的 selfIds）的不要；按赞降序、点赞相同按原顺序，最多 limit 条
  // （不给就是 REPLY_MAX；h12 多读几页时每页传 Infinity 不截断，合并去重后再截）。
  // 候选带昵称，所以单独返回，不混进 mapHotComments 的输出
  function mapReplyCandidates(resp, ids, limit) {
    var list = resp && Array.isArray(resp.comment_info) ? resp.comment_info : [], out = [];
    for (var i = 0; i < list.length; i++) {
      var c = list[i];
      if (!c || typeof c !== "object") continue;
      var rid = str(c.reply_comment_id), cid = str(c.comment_id).trim();
      if ((rid !== "" && rid !== "0") || !cid || ids.indexOf(str(c.username)) >= 0) continue;
      var text = oneSpace(c.content).slice(0, HOT_CHARS).trim();
      if (!text) continue;
      out.push({ comment_id: cid, nickname: oneSpace(c.nickname), content: text, like_count: num(c.like_count), i: i });
    }
    out.sort(function (a, b) { return b.like_count - a.like_count || a.i - b.i; });
    return out.slice(0, limit === undefined ? REPLY_MAX : limit).map(function (c) {
      return { comment_id: c.comment_id, nickname: c.nickname, content: c.content, like_count: c.like_count };
    });
  }

  // h12：reply_want 是正整数才算（Python 那边已校验，页面再认一次）；不是就当没带，走 h11 的老路
  function replyWant(v) { return typeof v === "number" && isFinite(v) && v > 0 && Math.floor(v) === v ? v : 0; }

  // h12：第一页之后接着往下读评论区，凑够 need 个候选（按 comment_id 去重）。不抛错，出错、到底、读满页数、
  // 再翻一页（最长停顿 + 一次读接口最长）会过 deadlineMs 都停，用已经读到的。page1 是第一页返回，first 是第一页的候选（已去重）
  function moreReplyCandidates(page1, first, need, deadlineMs, ids, objectId, ctx, es) {
    var all = first.slice(), seen = {}, n = 1;
    first.forEach(function (c) { seen[c.comment_id] = true; });
    function step(resp, sent) {
      if (all.length >= need || n >= REPLY_PAGES || !listMore(resp, sent)) return Promise.resolve(all);
      if (deadlineMs !== null && Date.now() + REPLY_GAP_MAX_MS + READ_TIMEOUT_MS > deadlineMs) return Promise.resolve(all);
      var lb = str(resp.last_buffer);
      var gap = REPLY_GAP_MIN_MS + Math.floor(Math.random() * (REPLY_GAP_MAX_MS - REPLY_GAP_MIN_MS + 1));
      return sleep(gap).then(function () {
        var base = baseFor(["pc_findergetcommentlist"], {});
        return readCgi("pc_findergetcommentlist", listReq(base, objectId, ctx, es, lb));
      }).then(function (next) {
        n++;
        mapReplyCandidates(next, ids, Infinity).forEach(function (c) {
          if (!seen[c.comment_id]) { seen[c.comment_id] = true; all.push(c); }
        });
        return step(next, lb);
      }, function () { return all; });
    }
    return step(page1, "");
  }

  function musicOf(desc) { // 先 img_feed_bgm_info，没有再 follow_post_info.music_info；两个都空就是 null
    var cands = [desc.img_feed_bgm_info, desc.follow_post_info && desc.follow_post_info.music_info];
    for (var i = 0; i < cands.length; i++) {
      var m = cands[i];
      if (m && typeof m === "object" && (str(m.name) || str(m.artist))) return { name: str(m.name), artist: str(m.artist) };
    }
    return null;
  }

  function hasMedia(desc) { return !!(desc && Array.isArray(desc.media) && desc.media.length); }

  // object_desc → 媒体信息。作品类型只看 media_type（视频作品也会带 img_feed_bgm_info）。
  // 返回 {data} 或 {error}；错误文字只写缺哪个字段，不带任何地址、令牌、钥匙
  function mapPostMedia(desc) {
    var m0 = desc.media[0] || {}, mt = num(desc.media_type) || num(m0.media_type), i;
    if (mt === 4) {
      var miss = [];
      if (!str(m0.url)) miss.push("url");
      if (!str(m0.url_token)) miss.push("url_token");
      if (!str(m0.decode_key)) miss.push("decode_key");
      if (miss.length) return { error: "视频作品缺少 " + miss.join("、") };
      var specs = [], sp = Array.isArray(m0.spec) ? m0.spec : [];
      for (i = 0; i < sp.length; i++) {
        if (!sp[i] || typeof sp[i] !== "object") continue;
        specs.push({ file_format: str(sp[i].file_format), bit_rate: num(sp[i].bit_rate), width: num(sp[i].width), height: num(sp[i].height) });
      }
      var dur = num(m0.video_play_len) || (sp[0] ? Math.round(num(sp[0].duration_ms) / 1000) : 0);
      return { data: { kind: "video", media: { url: str(m0.url) + str(m0.url_token), decode_key: str(m0.decode_key), duration: dur,
                                                size: num(m0.file_size), specs: specs, cover_url: str(m0.cover_url) } } };
    }
    if (mt === 2) {
      var images = [];
      for (i = 0; i < desc.media.length; i++) {
        var im = desc.media[i];
        if (im && str(im.url)) images.push({ url: str(im.url), width: num(im.width), height: num(im.height) });
      }
      if (!images.length) return { error: "图片作品里没有一张带 url 的图片" };
      var first = desc.media[0] || {};
      return { data: { kind: "images", images: images, music: musicOf(desc),
                       cover_url: str(first.thumb_url) || str(first.url) } };
    }
    return { error: "不认识的作品类型 media_type=" + mt };
  }

  // ---- 页面状态：从页面自己的请求里被动记下来 ----
  var origInvoke = null;
  var tpls = {};          // 接口名 → 页面最近一次请求里的 finder_basereq；"*" 是任意接口最近一次
  var extras = {};        // 接口名 → 页面请求里除 url/cgi_cmdid/req_json 以外的简单参数
  var enterSession = "";  // 评论列表请求里的 enter_session_id
  var userver;            // userver_for_h5
  var selfInfo = null;
  var lastBlogger = null;
  var objCtx = {};        // 视频编号 → 刚刷新过的 {nonce, sb, t}（核对复用）
  var upCache = {};       // 博主 username → { objs: {作品编号 → 作品}, pages: {第几页 → 页}, used }（h10 主页缓存）
  var upTick = 0;         // 记下、用到的先后（同一毫秒里也分得出），丢「最久没用的」按它

  // map 里超过 max 条就丢掉 key 这个字段最小的（最早记下、最久没用的）
  function dropOldest(map, max, key) {
    var ids = Object.keys(map);
    if (ids.length <= max) return;
    ids.sort(function (a, b) { return map[a][key] - map[b][key]; });
    for (var i = 0; i < ids.length - max; i++) delete map[ids[i]];
  }

  function upFor(u, create) { // 这个博主的缓存；用到一次就算「最近用过」
    var c = Object.prototype.hasOwnProperty.call(upCache, u) ? upCache[u] : null;
    if (!c && !create) return null;
    if (!c) c = upCache[u] = { objs: {}, pages: {} };
    c.used = ++upTick;
    dropOldest(upCache, UP_MAX_BLOGGERS, "used");
    return c;
  }

  // 读到博主主页的一页就记下来（扫描、找视频、读素材都走这里）。sent：这一页请求里带的 last_buffer。返回记下的这一页。
  // 只记这个博主自己的作品（带了 username 又不是他的不记，和 pageTimes 一个口径）
  function notePage(u, n, sent, resp) {
    var c = upFor(u, true), now = Date.now(), list = resp && Array.isArray(resp.object) ? resp.object : [];
    for (var i = 0; i < list.length; i++) {
      var o = list[i];
      if (!o || typeof o !== "object" || !str(o.id) || (u && o.username && str(o.username) !== u)) continue;
      c.objs[str(o.id)] = { nonce: str(o.object_nonce_id), sb: str(o.session_buffer), pub: toSec(o.createtime),
                            desc: hasMedia(o.object_desc) ? o.object_desc : null, t: now, s: ++upTick };
    }
    var tm = pageTimes(resp, u);
    var p = c.pages[n] = { n: n, sent: str(sent), last: str(resp && resp.last_buffer), more: userPageMore(resp, sent),
                           newest: tm.newest, oldest: tm.oldest, t: now, s: ++upTick };
    dropOldest(c.objs, UP_MAX_OBJECTS, "s");
    dropOldest(c.pages, UP_MAX_PAGES, "s");
    return p;
  }

  // 记缓存只是辅助：记某一页出了异常（页面数据长得不对）就跳过，扫描、找视频照常往下走（这一页当作没有发布时间范围）。
  // 页面只报一次「缓存记录出错」和异常类型（小助手控制台打一行），不带任何取值
  var cacheErrNoted = false;
  function errName(e) {
    var nm = e && typeof e.name === "string" ? e.name : "";
    return /^[A-Za-z]{1,40}$/.test(nm) ? nm : "Error";
  }
  function notePageSafe(u, n, sent, resp) {
    try { return notePage(u, n, sent, resp); } catch (e) {
      if (!cacheErrNoted) { cacheErrNoted = true; probe("note", { what: "cache_error", error: errName(e) }); }
      var p = { n: n, sent: "", last: "", more: false, newest: 0, oldest: 0 };
      try { p.sent = str(sent); p.last = str(resp && resp.last_buffer); p.more = userPageMore(resp, sent); } catch (e2) { /* 照样往下 */ }
      return p;
    }
  }

  // 缓存里 10 分钟内记下的这条作品：要上下文得有 session_buffer，要画面（needDesc）得有媒体信息；不能用就是 null
  function cachedHit(u, objectId, nonce, needDesc) {
    var c = upFor(u, false);
    var e = c && Object.prototype.hasOwnProperty.call(c.objs, objectId) ? c.objs[objectId] : null;
    if (!e || Date.now() - e.t > CTX_MAX_AGE_MS || !(needDesc ? e.desc : e.sb)) return null;
    return { nonce: e.nonce || nonce, sb: e.sb, desc: e.desc, t: e.t };
  }

  function observeReq(p, req) {
    var name = cgiName(p.url), base = req && req.finder_basereq, ex = {};
    if (/report/i.test(name)) return; // 统计、广告上报这类请求不当模板
    if (base && typeof base === "object") {
      tpls[name] = base;
      tpls["*"] = base;
      if (base.userver_for_h5 !== undefined) userver = base.userver_for_h5;
    }
    for (var k in p) {
      if (k !== "url" && k !== "cgi_cmdid" && k !== "req_json" && /^(string|number|boolean)$/.test(typeof p[k])) ex[k] = p[k];
    }
    extras[name] = ex;
    if (name === "pc_findergetcommentlist" && req && req.enter_session_id) enterSession = str(req.enter_session_id);
  }

  function observeRes(p, req, res, reqPath) { // reqPath：发请求时页面的路径（响应回来时可能已经跳走）
    var name = cgiName(p.url);
    if (name !== "pc_finderinit" && name !== "pc_finderuserpage") return;
    var j = judge(res);
    if (j.status !== "ok") return;
    if (name === "pc_finderinit") noteSelf(mapSelf(j.resp), j.resp);
    else if (isProfileLoad(req, reqPath)) noteBlogger(mapBlogger(req, j.resp, Date.now()));
  }

  function noteSelf(s, resp) {
    if (resp && resp.userver_for_h5 !== undefined) userver = resp.userver_for_h5;
    if (!s) return;
    var changed = !selfInfo || selfInfo.username !== s.username || selfInfo.nickname !== s.nickname;
    if (!s.wx && selfInfo && selfInfo.username === s.username) s.wx = selfInfo.wx; // 别的响应没带时保留已知的
    selfInfo = s;
    // 心跳靠 hello 拿到自己的身份；探查记录里由 addon 脱敏
    if (changed) probe("hello", { href: location.pathname, ua: navigator.userAgent, username: s.username, nickname: s.nickname });
  }

  function noteBlogger(b) {
    if (!b) return;
    lastBlogger = b;
    try { window.localStorage.setItem(BLOGGER_KEY, JSON.stringify(b)); } catch (e) { /* 存不了就只用本窗口的 */ }
  }

  function storedBlogger() {
    try { return safeParse(window.localStorage.getItem(BLOGGER_KEY)); } catch (e) { return null; }
  }

  // 本窗口能做什么：轮询时报给 bridge，需要能力的命令只交给做得了的窗口
  function hasCommentArea() { return !!(tpls.pc_findergetcommentlist || tpls.pc_findergetcommentdetail); }
  function currentBlogger() { return pickBlogger([lastBlogger, storedBlogger()], Date.now()); }
  function capabilities() {
    var caps = [];
    if (hasCommentArea()) caps.push("comment");
    if (currentBlogger()) caps.push("blogger");
    return caps;
  }

  // ---- 探查（h10 附带，给下一版「回复热评」看清页面自己的回复、楼中楼请求长什么样）----
  // 只看页面自己发的评论类请求（小助手自己发的走 origInvoke，不经过这里），把请求和返回换成结构：
  // 字段名、值的类型、字符串和数组的长度，不带任何取值（内容、编号、用户名、buffer 都不带，数字只写 num）。
  // 同一个接口、同一形状（不看长度）每个窗口只报一次，小助手控制台打一行「探查：…」。不改请求、不多发请求
  var SHAPE_DEPTH = 4, SHAPE_KEYS = 60, SHAPE_SEEN_MAX = 200;
  var SHAPE_KEY_RE = /^[A-Za-z_][A-Za-z0-9_]{0,40}$/;
  var SHAPE_TRIGGER_RE = /^(last_buffer|.*(reply|root|parent|level_?two|sub_?comment|expand).*)$/i;
  var shapeSeen = {}, shapeCount = 0;

  function shapeKey(k) { // 键名像取值（用户名、长编号、wxid）就换成 <key>
    return SHAPE_KEY_RE.test(k) && !/\d{3,}/.test(k) && !/^wxid_/i.test(k) ? k : "<key>";
  }

  // 值 → 结构：字符串 "str:长度"、数字 "num"、布尔 "bool"、"null"；数组 ["arr:长度", 第一项的结构]（空数组 ["arr:0"]）；
  // 对象逐个字段换（最多 60 个）。对象、数组只展开到第 4 层，再深只写 "obj:字段数" / "arr:长度"
  function describeShape(v, depth) {
    if (v === null) return "null";
    if (v === undefined) return "undef";
    var t = typeof v;
    if (t === "string") return "str:" + v.length;
    if (t === "number") return "num";
    if (t === "boolean") return "bool";
    if (Array.isArray(v)) {
      if (depth > SHAPE_DEPTH) return "arr:" + v.length;
      return v.length ? ["arr:" + v.length, describeShape(v[0], depth + 1)] : ["arr:0"];
    }
    if (t !== "object") return t;
    var keys = Object.keys(v), out = {};
    if (depth > SHAPE_DEPTH) return "obj:" + keys.length;
    for (var i = 0; i < keys.length && i < SHAPE_KEYS; i++) out[shapeKey(keys[i])] = describeShape(v[keys[i]], depth + 1);
    if (keys.length > SHAPE_KEYS) out._more = "obj:" + (keys.length - SHAPE_KEYS);
    return out;
  }

  function shapeFilled(v) { // 字段有值：非空字符串、不是 "0"、非空数组或对象
    if (v && typeof v === "object") return Array.isArray(v) ? v.length > 0 : Object.keys(v).length > 0;
    var s = str(v);
    return s !== "" && s !== "0";
  }

  // 要不要报这个请求：发评论（含回复）都报；评论列表、评论详情只在带了翻页（last_buffer）或回复、楼中楼一类的非空字段时报；
  // 名字里带 comment 的其他接口（楼中楼可能另有接口）都报；上报类、和评论无关的不报
  function shapeWanted(name, req) {
    if (!/comment/i.test(name) || /report/i.test(name)) return false;
    if (name !== "pc_findergetcommentlist" && name !== "pc_findergetcommentdetail") return true;
    if (!req || typeof req !== "object") return false;
    for (var k in req) {
      if (Object.prototype.hasOwnProperty.call(req, k) && SHAPE_TRIGGER_RE.test(k) && shapeFilled(req[k])) return true;
    }
    return false;
  }

  function shapeOfReq(p, req) { // params：url、req_json 以外的调用参数；req：解开的 req_json
    var params = {};
    for (var k in p) if (k !== "url" && k !== "req_json") params[k] = p[k];
    return { params: describeShape(params, 0), req: describeShape(req, 0) };
  }

  function shapeOfRes(res) { // envelope：回调拿到的外层（去掉 resp_json）；resp：解开的 resp_json
    var env = res, resp, k, has = false;
    if (res && typeof res === "object" && res.jsapi_resp && typeof res.jsapi_resp === "object" &&
        Object.prototype.hasOwnProperty.call(res.jsapi_resp, "resp_json")) {
      var jr = {}, raw = res.jsapi_resp.resp_json, parsed = typeof raw === "string" ? safeParse(raw) : raw;
      for (k in res.jsapi_resp) if (k !== "resp_json") jr[k] = res.jsapi_resp[k];
      env = {};
      for (k in res) env[k] = k === "jsapi_resp" ? jr : res[k];
      resp = parsed === null && typeof raw === "string" ? raw : parsed;
      has = true;
    }
    var out = { envelope: describeShape(env, 0) };
    if (has) out.resp = describeShape(resp, 0);
    return out;
  }

  function noteShape(name, dir, status, shape) { // dir：req=请求，res=返回（带 judge 的判定）
    var key = name + "|" + dir + "|" + status + "|" + JSON.stringify(shape).replace(/"(str|arr|obj):\d+"/g, '"$1"');
    if (shapeSeen[key] || shapeCount >= SHAPE_SEEN_MAX) return;
    shapeSeen[key] = true;
    shapeCount++;
    var data = { cgi: name, dir: dir, shape: shape };
    if (dir === "res") data.status = status;
    probe("shape", data);
  }

  // 1) 记录 WeixinJSBridge.invoke（保留原函数，不改变页面行为）
  function hookBridge() {
    var b = window.WeixinJSBridge;
    if (!b || typeof b.invoke !== "function") return false;
    if (b.__sph_hooked) return true;
    origInvoke = b.invoke.bind(b);
    b.invoke = function (api, params, cb) {
      var p = params || {};
      var rec = { api: api, url: p.url, cgi_cmdid: p.cgi_cmdid, req: p.req_json ? safeParse(p.req_json) : null };
      var reqPath = location.pathname;
      try { if (api === "finderH5ExtTransfer") observeReq(p, rec.req); } catch (e) { /* 不影响页面 */ }
      var shapeName = "";
      try {
        if (api === "finderH5ExtTransfer" && shapeWanted(cgiName(p.url), rec.req)) {
          shapeName = cgiName(p.url);
          noteShape(shapeName, "req", "", shapeOfReq(p, rec.req));
        }
      } catch (e) { /* 探查失败不影响页面 */ }
      var wrapped = cb;
      if (typeof cb === "function") {
        wrapped = function (res) {
          try { if (api === "finderH5ExtTransfer") observeRes(p, rec.req, res, reqPath); } catch (e) { /* 不影响页面 */ }
          try { if (shapeName) noteShape(shapeName, "res", judge(res).status, shapeOfRes(res)); } catch (e) { /* 同上 */ }
          var out = {};
          for (var k in rec) out[k] = rec[k];
          out.res = res;
          try {
            var rj = res && res.jsapi_resp && res.jsapi_resp.resp_json;
            if (typeof rj === "string") {
              var parsed = safeParse(rj); // resp_json 是 JSON 字符串，解开后才看得到结构
              if (parsed !== null) {
                out.resp = parsed;
                // 记录用的浅拷贝里去掉原字符串，避免同一份响应发两遍；页面自己拿到的 res 不动
                var jr = {};
                for (var k2 in res.jsapi_resp) jr[k2] = res.jsapi_resp[k2];
                delete jr.resp_json;
                jr.resp_json_len = rj.length;
                var r2 = {};
                for (var k3 in res) r2[k3] = res[k3];
                r2.jsapi_resp = jr;
                out.res = r2;
              }
            }
          } catch (e) { /* 不影响页面 */ }
          probe("bridge", out);
          return cb.apply(this, arguments);
        };
      } else {
        probe("bridge", rec);
      }
      return origInvoke(api, params, wrapped);
    };
    b.__sph_hooked = true;
    return true;
  }
  if (!hookBridge()) {
    document.addEventListener("WeixinJSBridgeReady", hookBridge, false);
    var tries = 0;
    var t = setInterval(function () { if (hookBridge() || ++tries > 60) clearInterval(t); }, 500);
  }

  // 2) 记录 channels.weixin.qq.com 下的 fetch / XHR（只发路径和响应；值由 addon 端去掉）
  function isChannels(u) {
    try { return new URL(u, location.href).hostname.indexOf("channels.weixin.qq.com") >= 0; }
    catch (e) { return false; }
  }
  function pathOf(u) { try { return new URL(u, location.href).pathname; } catch (e) { return String(u); } }
  function ours(u) { return pathOf(u).indexOf("/__sph_") === 0; }

  var origFetch = window.fetch;
  window.__sph_origFetch = origFetch; // 探查自己发 POST 用原始 fetch，不进下面的 hook
  if (typeof origFetch === "function") {
    window.fetch = function (input, init) {
      var url = typeof input === "string" ? input : (input && input.url) || "";
      var p = origFetch.apply(this, arguments);
      if (isChannels(url) && !ours(url)) {
        p.then(function (resp) {
          return resp.clone().text().then(function (txt) {
            probe("fetch", { path: pathOf(url), status: resp.status, res: safeParse(txt) });
          });
        }).catch(function () {});
      }
      return p;
    };
  }

  var origOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url) {
    this.__sph_url = url;
    return origOpen.apply(this, arguments);
  };
  var origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.send = function () {
    var xhr = this;
    var url = xhr.__sph_url || "";
    if (isChannels(url) && !ours(url)) {
      xhr.addEventListener("load", function () {
        var txt = "";
        try { txt = (xhr.responseType === "" || xhr.responseType === "text") ? xhr.responseText : ""; } catch (e) {}
        probe("xhr", { path: pathOf(url), status: xhr.status, res: safeParse(txt) });
      });
    }
    return origSend.apply(this, arguments);
  };

  // 3) 主动调用：走保存下来的原始 invoke，不进上面的被动记录，也不发探查信标
  function attempt(fn) { return new Promise(function (resolve) { resolve(fn()); }); }
  function getInvoke() { if (!origInvoke) hookBridge(); return origInvoke; }
  function notSent(msg) { var e = new Error(msg + "（评论没有发出）"); e.sent = false; return e; }
  function newRequestId() { return String(Date.now()) + String(1e6 + Math.floor(Math.random() * 1e6)).slice(1); }
  function newClientId() {
    try { if (window.crypto && typeof window.crypto.randomUUID === "function") return window.crypto.randomUUID(); } catch (e) {}
    return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, function (c) {
      var r = Math.floor(Math.random() * 16);
      return (c === "x" ? r : (r % 4) + 8).toString(16);
    });
  }

  function baseFor(names, opts) { // 按优先顺序找页面自己的请求当模板
    var tpl = null;
    for (var i = 0; i < names.length && !tpl; i++) tpl = tpls[names[i]] || null;
    tpl = tpl || tpls["*"];
    if (!tpl) throw new Error(NO_TEMPLATE);
    return baseFrom(tpl, opts, userver, newRequestId());
  }

  function cgiParams(name, req) {
    var p = {}, ex = extras[name] || {};
    for (var k in ex) p[k] = ex[k];
    p.url = CGI_PATH + name;
    p.cgi_cmdid = CGI[name];
    p.req_json = JSON.stringify(req);
    return p;
  }

  function readCgi(name, req) {
    return new Promise(function (resolve, reject) {
      var inv = getInvoke(), settled = false;
      if (!inv) throw new Error(NO_BRIDGE);
      var timer = setTimeout(function () {
        if (!settled) { settled = true; reject(new Error(name + " 在 " + READ_TIMEOUT_MS / 1000 + " 秒内没有返回")); }
      }, READ_TIMEOUT_MS);
      var done = function (res) {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        var j = judge(res);
        if (j.status === "ok") { resolve(j.resp); return; }
        var err = new Error(name + " 失败：" + j.text);
        err.rejected = j.status === "rejected";             // 服务器明确拒绝（不是超时、说不清）
        reject(err);
      };
      try { inv("finderH5ExtTransfer", cgiParams(name, req), done); }
      catch (e) { if (!settled) { settled = true; clearTimeout(timer); reject(new Error(name + " 调用出错：" + errText(e))); } }
    });
  }

  function getSelf() {
    return attempt(function () {
      if (selfInfo && selfInfo.username) return selfInfo;
      return readCgi("pc_finderinit", { finder_basereq: baseFor(["pc_finderinit"], {}) }).then(function (resp) {
        var s = mapSelf(resp);
        if (!s) throw new Error("页面没有返回自己的视频号用户名");
        noteSelf(s, resp);
        return s;
      });
    });
  }

  function ctxFromDetail(objectId, nonce, me) { // 评论详情 → 这个视频的 nonce 和 session_buffer
    return attempt(function () {
      var base = baseFor(["pc_findergetcommentdetail", "pc_findergetcommentlist"], { userver: true, rid: true, expt: true });
      return readCgi("pc_findergetcommentdetail", detailReq(base, objectId, nonce, me));
    }).then(function (resp) {
      var ctx = mapObjectCtx(resp, objectId, nonce);
      if (!ctx) throw new Error("返回里没有这个视频的 session_buffer");
      return ctx;
    });
  }

  // 找视频的这一次还能不能再开始读主页新的一页（之前要停约 1 秒）
  function upCapped(q) { return q.reads >= USERPAGE_MAX_PAGES; }
  function upLate(q, gap) { return Date.now() - q.started + gap >= q.budget; }
  function upFail(kind, msg) { var e = new Error(msg); e.kind = kind; throw e; }

  // 从第 first 页（请求带 firstSent）起往后翻博主主页找 q.objectId，读到的每一页都记进缓存。
  // 停下的原因写在错误的 kind 里：read=读取出错，over=翻过了这条的发布时间，end=没有下一页，lack=有这条但缺东西，stop=到上限
  function upRun(q, first, firstSent) {
    function page(n, sent) {
      q.reads++;
      return attempt(function () {
        var base = baseFor(["pc_finderuserpage"], { userver: true, rid: true });
        return readCgi("pc_finderuserpage", userPageReq(base, q.me, q.u, sent));
      }).then(function (resp) {
        var p = notePageSafe(q.u, n, sent, resp), hit = mapUserPageCtx(resp, q.objectId, q.nonce);
        if (hit && (q.needDesc ? hit.desc : hit.sb)) return hit;
        if (hit) upFail("lack", "主页第 " + n + " 页有这条作品，但没有" + (q.needDesc ? "媒体信息" : " session_buffer"));
        if (q.pub && p.oldest && p.oldest < q.pub) {
          upFail("over", "主页已经翻过这条作品的发布时间（第 " + n + " 页），没找到，可能已删除");
        }
        if (!p.more) {
          upFail("end", (first === 1 ? "主页读了 " + n : "主页从第 " + first + " 页读到第 " + n) + " 页已经到底，没有这条作品");
        }
        if (upCapped(q)) upFail("stop", "主页翻了 " + q.reads + " 页也没有这条作品");
        if (upLate(q, USERPAGE_GAP_MS)) {
          upFail("stop", "主页读了 " + q.reads + " 页没有这条作品；找视频的 " + q.budget / 1000 + " 秒用完了，没有再往下翻");
        }
        return sleep(USERPAGE_GAP_MS).then(function () { return page(n + 1, p.last); });
      }, function (e) {
        upFail("read", "主页第 " + n + " 页读取出错：" + errText(e));
      });
    }
    return page(first, firstSent);
  }

  // 在博主主页里找这条作品（h10）：发评论前、读热评、核对时拿上下文（freshCtx），读画面（postMedia）都走这里。
  // q = {objectId, nonce, me, u, pub, started, budget, needDesc}：pub 是任务给的发布时间（秒，平台给；0 = 没给），
  // started/budget 是找视频从什么时候算、最多用多久，needDesc=要画面（媒体信息），否则要 session_buffer。
  // 1) 缓存里 10 分钟内记下的这条直接用，不发请求；
  // 2) 给了发布时间、缓存里有 30 分钟内记下的页：按 pickStart 从中间某一页开始；否则从第 1 页；
  // 3) 往后翻，直到找到、没有下一页、翻过了这条的发布时间、读满 70 页（这一次找视频一共）、或时间用完，两页之间停约 1 秒；
  // 4) 从中间开始的读取出错、翻过头没找到、或读到底也没有（缓存记下以后主页可能有新作品顶下来、或删了作品，页码会错开）：
  //    退回从第 1 页再找一次（同一个总用时、同一个 70 页里）。从第 1 页找的失败照实报。
  // 成功给 {nonce, sb, desc, t}（t：缓存里记下的时间，刚读到的没有）
  function findVideo(q) {
    var hit = cachedHit(q.u, q.objectId, q.nonce, q.needDesc);
    if (hit) return Promise.resolve(hit);
    var c = upFor(q.u, false), start = q.pub && c ? pickStart(c.pages, q.pub, Date.now()) : null;
    q.reads = 0;
    if (upLate(q, 0)) return Promise.reject(new Error("找视频的 " + q.budget / 1000 + " 秒用完了，没有读主页"));
    if (!start || start.n === 1) return upRun(q, 1, "");
    return upRun(q, start.n, start.sent).catch(function (e) {
      if (e.kind !== "read" && e.kind !== "over" && e.kind !== "end") throw e;
      var why = "从缓存的第 " + start.n + " 页开始找：" + errText(e) + "；";
      if (upCapped(q)) throw new Error(why + "已经读了 " + q.reads + " 页，没有再从第 1 页重找");
      if (upLate(q, USERPAGE_GAP_MS)) throw new Error(why + "找视频的 " + q.budget / 1000 + " 秒用完了，没有再从第 1 页重找");
      return sleep(USERPAGE_GAP_MS).then(function () { return upRun(q, 1, ""); });
    });
  }

  // 拿这个视频新鲜的 nonce 和 session_buffer（发评论、读热评、核对评论都要）。来源依次：
  // 1) 给了博主用户名、主页缓存里 10 分钟内记下了这条（h10）：直接用，不发请求；
  // 2) 本窗口看到过页面自己的评论详情请求时，读详情；
  // 3) 没有详情模板、或详情读取失败，并且给了博主用户名：在博主主页里找（findVideo）。
  // h6 真机：只看到评论列表请求的窗口，拿列表模板凑的详情请求被判 ret=-2 Request Arguement Error。
  // 没给博主用户名时照旧只读详情（没有详情模板就退用列表模板）。
  // pub：任务给的发布时间（平台给，没给就是空）；started/budget：找视频从什么时候算、最多用多久，
  // 不给就是现在、100 秒（核对时用核对自己的开始时间和更短的时间）
  function freshCtx(objectId, nonce, me, username, pub, started, budget) {
    var u = str(username).trim(), t0 = started || Date.now(), ms = budget || CTX_BUDGET_MS;
    var hit = u ? cachedHit(u, objectId, nonce, false) : null;
    var useDetail = !u || !!tpls.pc_findergetcommentdetail;
    var first = hit ? Promise.resolve(hit)
      : (useDetail ? ctxFromDetail(objectId, nonce, me) : Promise.reject(new Error(NO_DETAIL_TPL)));
    return first.catch(function (e1) {
      if (!u) throw e1;
      var why1 = "评论详情：" + errText(e1) + "；博主主页：";
      return findVideo({ objectId: objectId, nonce: nonce, me: me, u: u, pub: toSec(pub), started: t0, budget: ms,
                         needDesc: false }).catch(function (e2) { throw new Error(why1 + errText(e2)); });
    }).then(function (ctx) {
      objCtx[objectId] = { nonce: ctx.nonce, sb: ctx.sb, t: ctx.t || Date.now() };
      return { nonce: ctx.nonce, sb: ctx.sb };
    });
  }

  function postComment(cmd) {
    var objectId = str(cmd.object_id).trim(), nonce = str(cmd.nonce_id).trim();
    var content = str(cmd.content).trim(), me = "", replyId = str(cmd.reply_comment_id).trim();
    if (!objectId || !nonce) return Promise.reject(notSent("缺少视频编号或 nonce_id"));
    if (!content) return Promise.reject(notSent("评论内容是空的"));
    if (!getInvoke()) return Promise.reject(notSent(NO_BRIDGE));
    // 发评论的 finder_basereq 只照本窗口评论区的请求来组，不拿别的接口的模板凑数（bridge 已按能力派发，这里兜底）
    if (!hasCommentArea()) return Promise.reject(notSent(NO_COMMENT_AREA));
    return getSelf().then(function (s) {
      me = s.username;
      return freshCtx(objectId, nonce, me, cmd.username, cmd.published_at).catch(function (e) {
        throw notSent("发评论前读取视频信息失败：" + errText(e));
      });
    }, function (e) {
      throw notSent("拿不到自己的视频号身份：" + errText(e));
    }).then(function (ctx) { return sendComment(me, objectId, ctx, content, replyId); });
  }

  // 回复被服务器拒绝时判断「要回复的热评不在了」（h11）。推断，不是按错误码：热评被删时的错误码没观察到。
  // 做法：被拒、而且服务器原文不像风控，就读一次目标热评的楼中楼第一页；这次读也被服务器拒绝（外层 ret 或
  // BaseResponse.Ret 非 0）才认为热评没了。读得到、读超时、读不出结果都不下这个结论。误判的代价只是平台把这条
  // 改发一级评论或进失败列表
  // 服务器原文像风控的不去读：和 Runner 里判风控的四个词一致，这里用 Unicode 转义写（本文件自己写的文字不能带这些词）
  var RISKY = /\u9891\u7e41|\u53d7\u9650|\u9650\u5236|\u98ce\u9669/;
  var REPLY_GONE = "要回复的热评不在了";
  function replyTargetGone(objectId, replyId) {
    return attempt(function () {
      return readCgi("pc_findergetcommentlist", threadReq(threadBase(), objectId, replyId, ""));
    }).then(function () { return false; }, function (e) { return !!(e && e.rejected); });
  }

  function sendComment(me, objectId, ctx, content, replyId) { // 到这一步之前的失败都肯定没发出；之后只有服务器明确拒绝才算没发出
    return new Promise(function (resolve, reject) {
      var inv = getInvoke(), params;
      try {
        if (!inv) throw new Error(NO_BRIDGE);
        var base = baseFor(["pc_findergetcommentlist", "pc_findergetcommentdetail"], { userver: true, rid: true, expt: true });
        params = { url: CGI_PATH + "pc_findercomment", cgi_cmdid: CGI.pc_findercomment, is_security_check: true, scope: "finderLive",
                   req_json: JSON.stringify(commentReq(base, me, objectId, ctx, content, newClientId(), replyId)) };
      } catch (e) { reject(notSent("组装发评论请求失败：" + errText(e))); return; }
      try {
        inv("finderH5ExtTransfer", params, function (res) {
          try {
            var j = judge(res);
            if (j.status === "ok") {
              var done = { sent: true }, cid = replyId && j.resp ? str(j.resp.comment_id).trim() : "";
              if (cid) done.comment_id = cid;               // 回复才带：核对时在楼中楼里按编号找
              resolve(done);
            } else if (j.status === "rejected") {
              var why = "服务器没有接受这条评论：" + j.text;
              if (!replyId || RISKY.test(j.text)) { reject(notSent(why)); return; }
              replyTargetGone(objectId, replyId).then(function (gone) {
                reject(notSent(gone ? REPLY_GONE + "：读不到它的楼中楼（" + j.text + "）" : why));
              });
            }
            else reject(new Error("发评论的结果不明确（" + j.text + "），请先到评论区确认，不要直接重发"));
          } catch (e) { reject(new Error("发评论的返回无法解析（" + errText(e) + "），请先到评论区确认")); }
        });
      } catch (e) {
        reject(new Error("发评论时出错，可能已经发出（" + errText(e) + "），请先到评论区确认"));
      }
    });
  }

  function sleep(ms) { return new Promise(function (resolve) { setTimeout(resolve, ms); }); }
  function verifyUsed(started) { return Date.now() - started; }
  var VERIFY_SLOW = "核对已用了 " + VERIFY_BUDGET_MS / 1000 + " 秒以上，";

  // 读一遍评论区：从第一页起按 last_buffer 往下翻，最多 VERIFY_MAX_PAGES 页。不抛错，结果是 {found, pages, why}：
  // pages 是这一遍读成功的页数；why 是这一遍提前停下的原因（某页读取出错、核对用时到了）。到底、没有翻页标记算正常读完
  function verifyRound(round, objectId, ctx, es, want, started) {
    var again = round > 1 ? "重读时" : "";
    function page(n, lastBuffer) {
      if (verifyUsed(started) >= VERIFY_BUDGET_MS) {
        return Promise.resolve({ found: false, pages: n - 1, why: VERIFY_SLOW + again + "没有再读第 " + n + " 页" });
      }
      return attempt(function () {
        if (want.root) return readCgi("pc_findergetcommentlist", threadReq(threadBase(), objectId, want.root, lastBuffer));
        var base = baseFor(["pc_findergetcommentlist"], {});
        return readCgi("pc_findergetcommentlist", listReq(base, objectId, ctx, es, lastBuffer));
      }).then(function (resp) {
        if (findOwnComment(resp, want.ids, want.content, want.sentSec, want.sentId)) return { found: true, pages: n };
        if (n >= VERIFY_MAX_PAGES || !listMore(resp, lastBuffer)) return { found: false, pages: n };
        return page(n + 1, str(resp.last_buffer));
      }, function (e) {
        return { found: false, pages: n - 1, why: again + "评论区第 " + n + " 页读取出错：" + errText(e) };
      });
    }
    return page(1, "");
  }

  // 两遍都没找到：pages 取读得最深的那一遍；提前停下的原因放进 note（只有文字说明，不带令牌、翻页标记的值）
  function verifyNotFound(r1, r2, extra) {
    var whys = [r1.why, r2 && r2.why, extra].filter(Boolean);
    var out = { found: false, pages: Math.max(r1.pages, r2 ? r2.pages : 0) };
    if (whys.length) out.note = whys.join("；");
    return out;
  }

  // 回读核对：等约 3 秒 → 一遍最多 3 页 → 没找到等约 8 秒 → 从第一页再读一遍。视频上下文只拿一次（优先用发评论时
  // 刚记下的 objCtx），两遍、每页都用它。第一遍连第一页都读不出来就报错（Runner 报「核对出错」）；
  // 读到过至少一页但没找到就回 {found:false, pages}（Runner 报「评论区前 N 页没读到」）。只发读请求。
  // 要重新找视频时（h10），找视频从核对开始算、最多用到 45 − 3 秒：再晚拿到上下文也来不及读评论区了
  function verifyComment(cmd) { // cmd.sent_at：发出时间（秒），Runner 给；没给就按现在
    var objectId = str(cmd.object_id).trim(), nonce = str(cmd.nonce_id).trim();
    var content = str(cmd.content), started = Date.now(), want = null, ctx = null, es = "";
    var sentSec = toSec(cmd.sent_at) || Math.floor(started / 1000);
    var rootId = str(cmd.reply_comment_id).trim();        // 回复（h11）：到目标热评的楼中楼里核对，不需要视频上下文
    if (!objectId || !squash(content)) return Promise.reject(new Error("缺少视频编号或评论内容"));
    return getSelf().then(function (s) {
      want = { ids: selfIds(s), content: content, sentSec: sentSec };
      if (rootId) { want.root = rootId; want.sentId = str(cmd.sent_comment_id).trim(); return null; }
      var c = objCtx[objectId];
      if (c && Date.now() - c.t <= CTX_MAX_AGE_MS) return c;
      return freshCtx(objectId, nonce, s.username, cmd.username, cmd.published_at, started,
                      VERIFY_BUDGET_MS - VERIFY_FIRST_WAIT_MS);
    }).then(function (c) {
      ctx = c;
      es = enterSession || String(Date.now());           // 同一次核对的每一页用同一个 enter_session_id
      var used = verifyUsed(started);
      if (used + VERIFY_FIRST_WAIT_MS > VERIFY_BUDGET_MS) {
        throw new Error("读视频信息已用了 " + Math.floor(used / 1000) + " 秒，离核对的 " + VERIFY_BUDGET_MS / 1000 +
                        " 秒不到 " + VERIFY_FIRST_WAIT_MS / 1000 + " 秒，没有读评论区");
      }
      return sleep(VERIFY_FIRST_WAIT_MS);
    }).then(function () {
      return verifyRound(1, objectId, ctx, es, want, started);
    }).then(function (r1) {
      if (r1.found) return { found: true };
      if (!r1.pages) throw new Error(r1.why || "评论区第 1 页没有读出来");
      var used = verifyUsed(started);
      if (used + VERIFY_RETRY_WAIT_MS > VERIFY_BUDGET_MS) {
        var skip = "核对已用了 " + Math.floor(used / 1000) + " 秒，离 " + VERIFY_BUDGET_MS / 1000 + " 秒不到 " +
                   VERIFY_RETRY_WAIT_MS / 1000 + " 秒，没有再重读";
        return verifyNotFound(r1, null, r1.why && r1.why.indexOf(VERIFY_SLOW) === 0 ? "" : skip);
      }
      return sleep(VERIFY_RETRY_WAIT_MS).then(function () {
        return verifyRound(2, objectId, ctx, es, want, started);
      }).then(function (r2) { return r2.found ? { found: true } : verifyNotFound(r1, r2, ""); });
    });
  }

  // 评论列表第一页的一级评论，按赞取前 20 条；cmd.username 是博主，没有详情模板时在他的主页里找（cmd.published_at 帮着定位）
  // h12：带 cmd.reply_want（正整数）时，回复候选再往下翻页凑 2 × reply_want 个（热评仍只来自第一页）；
  // cmd.deadline_ms 是绝对截止时间（毫秒，Python 按命令入队时间算好，和 Date.now() 直接比），现在加一次最长停顿再加
  // 一次读接口最长超过它就不再翻。不带 reply_want 时和 h11 一模一样（deadline_ms 不传也不看）
  function hotComments(cmd) {
    var objectId = str(cmd.object_id).trim(), nonce = str(cmd.nonce_id).trim();
    if (!objectId || !nonce) return Promise.reject(new Error("缺少视频编号或 nonce_id"));
    var me = null, ctx = null, es = "", want = replyWant(cmd.reply_want);
    var deadlineMs = typeof cmd.deadline_ms === "number" && isFinite(cmd.deadline_ms) ? cmd.deadline_ms : null;
    return getSelf().then(function (s) {
      me = s;
      return freshCtx(objectId, nonce, s.username, cmd.username, cmd.published_at);
    }).then(function (c) {
      ctx = c;
      es = enterSession || String(Date.now());
      var base = baseFor(["pc_findergetcommentlist"], {});
      return readCgi("pc_findergetcommentlist", listReq(base, objectId, ctx, es));
    }).then(function (resp) {
      var out = { comments: mapHotComments(resp), candidates: mapReplyCandidates(resp, selfIds(me)) };
      if (!want) return out;
      var ids = selfIds(me), first = mapReplyCandidates(resp, ids, Infinity), seen = {}, uniq = [];
      first.forEach(function (c) { if (!seen[c.comment_id]) { seen[c.comment_id] = true; uniq.push(c); } });
      return moreReplyCandidates(resp, uniq, 2 * want, deadlineMs, ids, objectId, ctx, es).then(function (all) {
        all.forEach(function (c, i) { c.i = i; });
        all.sort(function (a, b) { return b.like_count - a.like_count || a.i - b.i; });
        out.candidates = all.slice(0, 2 * want).map(function (c) {
          return { comment_id: c.comment_id, nickname: c.nickname, content: c.content, like_count: c.like_count };
        });
        return out;
      });
    });
  }

  function findObjectDesc(resp, objectId) { // 响应里这条作品的 object_desc（要有 media 才算）
    var list = resp && Array.isArray(resp.object) ? resp.object : (resp && resp.object ? [resp.object] : []);
    for (var i = 0; i < list.length; i++) {
      var o = list[i];
      if (o && typeof o === "object" && str(o.id) === objectId && hasMedia(o.object_desc)) return o.object_desc;
    }
    return null;
  }

  // 作品的视频/图片信息。来源依次：主页缓存里 10 分钟内记下的（h10）→ 评论详情 → 在博主主页里找（findVideo，同发评论前，
  // 不再只看第一页；cmd.published_at 帮着定位）。
  // 规则同 freshCtx：给了博主、而本窗口没看到页面自己的详情请求时，不发注定失败的详情请求，直接在主页里找
  function postMedia(cmd) {
    var objectId = str(cmd.object_id).trim(), nonce = str(cmd.nonce_id).trim(), u = str(cmd.username).trim(), me = "";
    var started = Date.now(), why1 = "";
    if (!objectId || !nonce) return Promise.reject(new Error("缺少视频编号或 nonce_id"));
    return getSelf().then(function (s) {
      me = s.username;
      var hit = u ? cachedHit(u, objectId, nonce, true) : null;
      if (hit) return hit.desc;
      if (u && !tpls.pc_findergetcommentdetail) { why1 = NO_DETAIL_TPL; return null; }
      var base = baseFor(["pc_findergetcommentdetail", "pc_findergetcommentlist"], { userver: true, rid: true, expt: true });
      return readCgi("pc_findergetcommentdetail", detailReq(base, objectId, nonce, me)).then(function (resp) {
        var d = findObjectDesc(resp, objectId);
        if (!d) why1 = "返回里没有这条作品的媒体信息";
        return d;
      }, function (e) { why1 = errText(e); return null; });
    }).then(function (desc) {
      if (desc) return desc;
      var head = NO_MEDIA + "：评论详情：" + why1 + "；";
      if (!u) throw new Error(head + "没给博主用户名，没法在主页里找");
      return findVideo({ objectId: objectId, nonce: nonce, me: me, u: u, pub: toSec(cmd.published_at), started: started,
                         budget: CTX_BUDGET_MS, needDesc: true }).then(
        function (hit) { return hit.desc; }, function (e) { throw new Error(head + "博主主页：" + errText(e)); });
    }).then(function (desc) {
      var r = mapPostMedia(desc);
      if (r.error) throw new Error(r.error);
      return r.data;
    });
  }

  // 扫描时按 last_buffer 往后翻博主主页（写法同找视频的 upRun：userPageReq + 上一页返回的 last_buffer），每一页都记进主页缓存。
  // 视频按主页顺序（新的在前），翻页时重复出现的同一条只留第一次。够不够 want 条按每页返回的原始条数累计
  // （已删除的、不是这个博主的也算进去），所以 want 不超过一页的条数时只读一页（真机每页 15 条）。
  // reached_end 只在确实没有下一页、而且这次一条没少报时才是 true；读够了、到了 70 页或 120 秒停下都是 false。
  // 第 1 页出错照常报错；第 2 页起出错不丢前面读到的：带上已收集的视频、reached_end=false，
  // stopped 里写哪一页出错和服务器原文，Runner 据此判风控
  function scanUserPages(me, u, want, started) {
    var videos = [], seen = {}, raw = 0;
    function page(n, lastBuffer) {
      return attempt(function () {
        var base = baseFor(["pc_finderuserpage"], { userver: true, rid: true });
        return readCgi("pc_finderuserpage", userPageReq(base, me, u, lastBuffer));
      }).then(function (resp) {
        notePageSafe(u, n, lastBuffer, resp);
        var got = mapVideos(resp, u);
        raw += resp && Array.isArray(resp.object) ? resp.object.length : 0;
        for (var i = 0; i < got.length; i++) {
          if (!seen[got[i].object_id]) { seen[got[i].object_id] = true; videos.push(got[i]); }
        }
        var more = userPageMore(resp, lastBuffer);
        if (!more || raw >= want) return { videos: videos.slice(0, want), reached_end: !more && videos.length <= want };
        if (n >= SCAN_MAX_PAGES || Date.now() - started + SCAN_PAGE_GAP_MS >= SCAN_BUDGET_MS) {
          return { videos: videos, reached_end: false };
        }
        return sleep(SCAN_PAGE_GAP_MS).then(function () { return page(n + 1, str(resp.last_buffer)); });
      }, function (e) {
        if (n === 1) throw e;
        return { videos: videos.slice(0, want), reached_end: false, stopped: "主页第 " + n + " 页读取出错：" + errText(e) };
      });
    }
    return page(1, "");
  }

  // 4) 命令通道：每 2 秒取一条命令，执行后回传结果
  var handlers = {
    ping: function () {
      return Promise.resolve({ url: location.href, bridge: !!origInvoke, time: Date.now() });
    },
    self: function () {
      return getSelf().then(function (s) { return { username: s.username, nickname: s.nickname }; });
    },
    // cmd.max_videos：平台要的条数（h8）；没给（旧平台）只读第一页，和以前一样
    user_videos: function (cmd) {
      var u = str(cmd.username).trim(), want = Math.floor(num(cmd.max_videos)), started = Date.now();
      if (!u) return Promise.reject(new Error("缺少博主的视频号用户名"));
      // 拿不到自己的身份时退回旧写法（finder_username 填博主）， 真机上服务器也接受
      return getSelf().then(function (s) { return s.username; }, function () { return u; }).then(function (me) {
        if (want > 0) return scanUserPages(me, u, want, started);
        return readCgi("pc_finderuserpage", userPageReq(baseFor(["pc_finderuserpage"], { userver: true, rid: true }), me, u))
          .then(function (resp) {
            notePageSafe(u, 1, "", resp);
            return { videos: mapVideos(resp, u), reached_end: !userPageMore(resp, "") };
          });
      });
    },
    search: function (cmd) { // 视频号网页里搜不到账号：空 query 表示「当前打开的博主」
      if (str(cmd.query).trim()) return Promise.reject(new Error(SEARCH_BY_NAME));
      var b = currentBlogger();
      return Promise.resolve({ accounts: b ? [b] : [] });
    },
    post_comment: postComment,
    verify_comment: verifyComment,
    hot_comments: hotComments,
    post_media: postMedia
  };

  function post(url, obj) {
    var xhr = new XMLHttpRequest();
    xhr.open("POST", url, true);
    xhr.setRequestHeader("Content-Type", "application/json");
    xhr.send(JSON.stringify(obj));
  }

  function runCmd(cmd) {
    if (!Object.prototype.hasOwnProperty.call(handlers, cmd.action)) {
      post(RES_URL, { id: cmd.id, ok: false, error: "不支持的命令：" + cmd.action, sent: false }); // 什么都没做
      return;
    }
    attempt(function () { return handlers[cmd.action](cmd); }).then(function (d) {
      post(RES_URL, { id: cmd.id, ok: true, data: d });
    }, function (e) {
      var out = { id: cmd.id, ok: false, error: errText(e) };
      if (e && e.sent === false) out.sent = false;
      post(RES_URL, out);
    });
  }

  function poll() {
    var xhr = new XMLHttpRequest(), caps = [];
    try { caps = capabilities(); } catch (e) { caps = []; }
    xhr.open("GET", CMD_URL + (caps.length ? "?can=" + caps.join(",") : ""), true);
    xhr.timeout = 4000;
    xhr.onload = function () {
      var cmd = safeParse(xhr.responseText);
      if (cmd && cmd.action && cmd.action !== "noop" && cmd.id !== lastCmdId) {
        lastCmdId = cmd.id;
        runCmd(cmd);
      }
    };
    xhr.send();
  }
  // 页面藏在后台时也继续轮询，只是浏览器可能把定时器放慢
  setInterval(poll, POLL_MS);
  probe("hello", { href: location.pathname, ua: navigator.userAgent });
})();
