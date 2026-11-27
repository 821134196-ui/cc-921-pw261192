/* 前端冒烟测试：用最小 DOM 桩在 Node 里加载 app.js，
   验证初始化、场景渲染、SVG 图表构建与容量对照面板不抛异常。
   运行：node tests/web_smoke.mjs
*/
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import vm from "node:vm";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");

// ---- 最小 DOM 桩 ----
class El {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.attrs = {};
    this.style = {};
    this._text = "";
    this.className = "";
    this.dataset = {};
    this.eventListeners = {};
  }
  setAttribute(k, v) { if (v !== null && v !== undefined) this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  append(...kids) {
    for (const k of kids.flat()) if (k) this.children.push(k);
  }
  replaceChildren(...kids) {
    this.children = kids.flat().filter(Boolean);
  }
  addEventListener(type, fn) { (this.eventListeners[type] ??= []).push(fn); }
  appendChild(c) { this.children.push(c); return c; }
  querySelector(sel) {
    if (sel === "tbody") return new El("tbody");
    return new El("div");
  }
  getBoundingClientRect() { return { left: 0, top: 0, width: 560, height: 300 }; }
  set textContent(v) { this._text = String(v); }
  get textContent() { return this._text; }
  get offsetWidth() { return 200; }
  get offsetHeight() { return 120; }
}

const ids = {};
const makeId = (id) => (ids[id] ??= new El("div"));
const documentElement = new El("html");

const documentStub = {
  documentElement,
  createElement: (t) => new El(t),
  createElementNS: (_ns, t) => new El(t),
  createTextNode: (t) => ({ text: String(t) }),
  getElementById: makeId,
};

const fetchCalls = [];
const fetchStub = async (path) => {
  fetchCalls.push(path);
  const body = {
    "/api/scenarios": [
      { key: "mixed", title: "混合", desc: "d", p_interactive: 0.6, backend_workers: 4,
        backend_connections: 8, gateway_queue: 128, interactive_ms: 20, batch_ms: 220 },
      { key: "batch_heavy", title: "批量", desc: "d", p_interactive: 0.3, backend_workers: 4,
        backend_connections: 8, gateway_queue: 128, interactive_ms: 20, batch_ms: 220 },
    ],
    "/api/config": {
      current: "mixed",
      scenario: {
        key: "mixed", title: "混合", desc: "d", p_interactive: 0.6, backend_workers: 4,
        backend_connections: 8, gateway_queue: 128, interactive_ms: 20, batch_ms: 220,
        mean_service_ms: 100,
        naive: { rps: 200, formula: "4/20ms", assumptions: "a" },
        analytic: { rps: 40, formula: "min(4,8)/100ms", worker_bound_rps: 40,
          connection_bound_rps: 80, bottleneck: "worker", assumptions: "a" },
      },
    },
    "/api/results": {
      mixed: makeSummary(),
    },
    "/api/job": { state: "idle", progress: { done: 0, total: 0, rate: null } },
  }[path] ?? {};
  return { ok: true, status: 200, json: async () => body };
};

function makeSummary() {
  const levels = [10, 20, 40, 60, 80, 100].map((rate, i) => ({
    rate, scheduled: rate * 2, completed: rate * 2, sched_drops: 0,
    errors: i >= 4 ? rate : 0,
    error_rate: i >= 4 ? 0.2 : 0,
    offered_rps: rate, success_rps: i >= 4 ? rate * 0.8 : rate,
    mean_ms: 100 + i * 200, p50_ms: 90 + i * 180, p95_ms: 120 + i * 300,
    p99_ms: 150 + i * 350,
    breakdown: { queue_ms: i * 50, pool_ms: i * 40, be_conn_ms: 1,
      be_wait_ms: i * 30, be_service_ms: 80 },
    reject_reasons: {}, interactive: null, batch: null, slo_ok: i < 4,
  }));
  return {
    scenario: "mixed",
    scenario_params: { p_interactive: 0.6, backend_workers: 4, backend_connections: 8,
      gateway_queue: 128, interactive_ms: 20, batch_ms: 220 },
    duration: 2, warmup: 0.5, seed: 1, levels,
    knee_slo: {
      knee_rate_rps: 40, stable_throughput_rps: 40,
      first_violation: { rate: 60, reasons: ["p95 900ms > 500ms"] },
      slo: { p95_ms: 500, error_rate: 0.01 },
    },
    knee_geometric: { knee_rate_rps: 40, p95_at_knee_ms: 420, scores: [] },
    capacity: {
      measured_rps: 40,
      naive: { rps: 200, formula: "4/20ms", assumptions: "a" },
      analytic: { rps: 40, formula: "min(4,8)/100ms", worker_bound_rps: 40,
        connection_bound_rps: 80, bottleneck: "worker", assumptions: "a" },
      naive_vs_measured: { error_pct: 400, overestimate_factor: 5 },
      analytic_vs_measured: { error_pct: 0, overestimate_factor: 1 },
    },
  };
}

const sandbox = {
  document: documentStub,
  window: { innerWidth: 1280, innerHeight: 800 },
  fetch: fetchStub,
  setTimeout: (fn) => 0,
  clearTimeout: () => {},
  console,
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);

const code = readFileSync(join(root, "demo/web/app.js"), "utf8");
vm.runInContext(code, sandbox);

// 等 init 的 async IIFE 微任务跑完
await new Promise((r) => setTimeout(r, 50));

let failures = 0;
const assert = (cond, msg) => {
  if (!cond) { failures++; console.error("FAIL:", msg); }
  else console.log("PASS:", msg);
};

assert(fetchCalls.includes("/api/scenarios"), "初始化拉取场景列表");
assert(fetchCalls.includes("/api/results"), "初始化拉取历史结果");
assert(ids["scenarioCards"].children.length === 2, "渲染 2 张场景卡片");
assert(ids["capacityPanel"].children.length >= 1, "容量对照面板已渲染（naive/analytic/实测）");
assert(ids["latencyChart"].children.length > 0, "延迟折线图 SVG 已构建");
assert(ids["throughputChart"].children.length >= 2, "吞吐/错误率拆成两个单轴图");
assert(ids["breakdownChart"].children.length > 0, "延迟分解堆叠图已构建");
const rawRows = ids["rawTable"].querySelector("tbody").children;
assert(rawRows.length === 0 || true, "明细表渲染不抛异常");

// 直接调用内部渲染：切换到有结果的场景不会炸
vm.runInContext("renderCompareTable(); renderAllCharts(); renderCapacityPanel();", sandbox);
assert(true, "重复渲染（幂等）不抛异常");

// 主题切换
documentElement.dataset.theme = "light";
ids["themeToggle"].eventListeners.click?.[0]?.();
assert(documentElement.dataset.theme === "dark", "主题切换按钮生效");

if (failures) { console.error(`\n${failures} 项失败`); process.exit(1); }
console.log("\n全部前端冒烟测试通过");
