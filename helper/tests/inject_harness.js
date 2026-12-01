// 测试用：在 node 的 vm 沙箱里运行 inject.js，用假的 WeixinJSBridge / XHR / 定时器驱动命令通道。
// 用法：node inject_harness.js <inject.js> <scenario.json>，结果以 JSON 打到 stdout。不连网、不需要 npm 包。
"use strict";
const fs = require("fs");
const vm = require("vm");

const [injectPath, scenarioPath] = process.argv.slice(2);
const src = fs.readFileSync(injectPath, "utf-8");
const scenario = JSON.parse(fs.readFileSync(scenarioPath, "utf-8"));
const clock = { now: scenario.now_ms || 1794445260000 };
const storageData = {};
const storage = {
  getItem: (k) => (Object.prototype.hasOwnProperty.call(storageData, k) ? storageData[k] : null),
  setItem: (k, v) => { storageData[k] = String(v); },
  removeItem: (k) => { delete storageData[k]; },
};

function makePage(opts) {
  const st = { invokes: [], results: [], beacons: [], cmds: [], polls: [], timeouts: new Map(), intervals: [],
               fired: [], pageRes: undefined };
  let timerId = 0;
  const responses = JSON.parse(JSON.stringify(opts.responses || {}));
  // keyed：{接口名: {请求里的 last_buffer: 返回 或 [返回…]}}，按请求带的 last_buffer 选返回（模拟一个能翻页的博主主页）；
  // 列表和 responses 一样按顺序取、最后一个一直重复；没有这个 last_buffer 就当没回调（同 "never"）
  const keyed = JSON.parse(JSON.stringify(opts.keyed || {}));
  const bridge = {
    invoke(api, params, cb) {
      if (st.pageRes !== undefined) {                       // 页面自己的请求（经过 inject.js 的钩子）
        const r = st.pageRes;
        st.pageRes = undefined;
        setImmediate(() => cb(r));
        return;
      }
      const at = clock.now;                                 // 发出这次调用时的假时钟（毫秒）
      if (opts.invoke_ms) clock.now += opts.invoke_ms;      // 模拟每次主动调用都要等这么久（测总用时）
      const name = String((params && params.url) || "").split("/").pop();
      let req = null;
      try { req = JSON.parse(params.req_json); } catch (e) { req = null; }
      const rest = {};
      for (const k of Object.keys(params || {})) if (k !== "req_json") rest[k] = params[k];
      st.invokes.push({ api, name, params: rest, req, at });
      let queue = responses[name];
      if (keyed[name]) {
        const k = String((req && req.last_buffer) || "");
        queue = Object.prototype.hasOwnProperty.call(keyed[name], k) ? keyed[name][k] : undefined;
        if (queue !== undefined && !Array.isArray(queue)) queue = keyed[name][k] = [queue];
      }
      const r =Array.isArray(queue) ? (queue.length > 1 ? queue.shift() : queue[0]) : undefined;
      if (r === undefined || r === "never") return;
      if (r === "throw") throw new Error("假 bridge 抛错");
      setImmediate(() => cb(r));
    },
  };
  class FakeXHR {
    open(method, url) { this.method = method; this.url = url; }
    setRequestHeader() {}
    addEventListener() {}
    send(body) {
      if (this.method === "GET" && String(this.url).split("?")[0] === "/__sph_cmd__") {
        const can = new URL(this.url, "https://channels.weixin.qq.com").searchParams.get("can");
        st.polls.push(can ? can.split(",") : []);           // 这个窗口轮询时报的能力
        this.responseText = JSON.stringify(st.cmds.shift() || { action: "noop" });
        this.status = 200;
        setImmediate(() => this.onload && this.onload());
      } else if (this.method === "POST" && this.url === "/__sph_res__") {
        st.results.push(JSON.parse(body));
      }
    }
  }
  const path = opts.path || "/web/pages/feed";
  const ctx = {
    console, URL,
    __clock: clock,
    location: { href: "https://channels.weixin.qq.com" + path, pathname: path },
    navigator: { userAgent: "harness", sendBeacon: (u, b) => { st.beacons.push(JSON.parse(b)); return true; } },
    document: { addEventListener() {} },
    XMLHttpRequest: FakeXHR,
    fetch: () => Promise.resolve({ status: 200, clone: () => ({ text: () => Promise.resolve("") }) }),
    setInterval: (fn, ms) => { st.intervals.push({ fn, ms }); return st.intervals.length; },
    clearInterval: () => {},
    setTimeout: (fn, ms) => {                               // 不会自己到点：由步骤里的 fire_timeouts / run_timers 触发
      if (typeof fn !== "function") throw new Error("不允许字符串定时器");
      const wait = Number(ms) || 0;
      st.timeouts.set(++timerId, { fn, ms: wait, due: clock.now + wait });
      return timerId;
    },
    clearTimeout: (id) => { st.timeouts.delete(id); },
    localStorage: storage,
    crypto: globalThis.crypto,
  };
  if (!opts.no_bridge) ctx.WeixinJSBridge = bridge;
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext("Date.now = function () { return __clock.now; };", ctx);
  vm.runInContext(src, ctx, { filename: "inject.js" });
  const poll = st.intervals.find((i) => i.ms === 2000);
  return { st, ctx, poll: () => poll.fn() };
}

async function settle(n = 40) {
  for (let i = 0; i < n; i++) await new Promise((r) => setImmediate(r));
}

async function main() {
  const pages = {};
  for (const [name, opts] of Object.entries(scenario.pages || { a: {} })) pages[name] = makePage(opts);
  for (const step of scenario.steps || []) {
    if (step.clock !== undefined) { clock.now = step.clock; continue; }
    const page = pages[step.page || "a"];
    if (step.page_call) {
      const c = step.page_call;
      page.st.pageRes = c.res;
      await new Promise((resolve) => {
        const params = Object.assign({}, c.extra || {}, { url: c.url, cgi_cmdid: c.cgi_cmdid, req_json: JSON.stringify(c.req) });
        page.ctx.WeixinJSBridge.invoke("finderH5ExtTransfer", params, () => resolve());
        if (c.navigate_to) {                                 // 请求发出后、响应回来前，页面内跳到别的路由
          page.ctx.location.pathname = c.navigate_to;
          page.ctx.location.href = "https://channels.weixin.qq.com" + c.navigate_to;
        }
      });
      await settle(5);
    } else if (step.cmd) {
      page.st.cmds.push(step.cmd);
      const before = page.st.results.length;
      page.poll();
      await settle();
      for (let round = 0; step.fire_timeouts && page.st.results.length === before && round < 5; round++) {
        const due = [...page.st.timeouts.values()];          // 模拟「等太久」：让所有挂着的超时立刻到点
        page.st.timeouts.clear();
        for (const t of due) t.fn();
        await settle();
      }
      // 模拟时间按顺序流逝：每次把最早到点的一个定时器拨到点（假时钟跟着走），直到这条命令有结果。不真等
      for (let round = 0; step.run_timers && page.st.results.length === before && round < 200; round++) {
        let next = null;
        for (const [id, t] of page.st.timeouts) if (!next || t.due < next[1].due) next = [id, t];
        if (!next) break;
        page.st.timeouts.delete(next[0]);
        if (next[1].due > clock.now) clock.now = next[1].due;
        page.st.fired.push(next[1].ms);
        next[1].fn();
        await settle();
      }
    }
  }
  const out = { pages: {}, storage: storageData };
  for (const [name, p] of Object.entries(pages)) {
    out.pages[name] = { results: p.st.results, invokes: p.st.invokes, beacons: p.st.beacons, polls: p.st.polls,
                        fired: p.st.fired };
  }
  process.stdout.write(JSON.stringify(out));
}

main().catch((e) => { process.stderr.write(String((e && e.stack) || e)); process.exit(1); });
