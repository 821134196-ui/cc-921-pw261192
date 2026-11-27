/* 双层服务容量实验台前端：原生 JS + 手绘 SVG，无任何外部依赖。
   图表色槽固定：1 蓝 / 2 橙 / 3 青 / 4 黄 / 5 紫，身份不随排名变化。 */
"use strict";

const SVGNS = "http://www.w3.org/2000/svg";
const state = {
  scenarios: [],
  current: null,
  config: null,
  results: {},   // scenarioKey -> summary
  pollTimer: null,
};

// ---------------- 基础工具 ----------------
const $ = (id) => document.getElementById(id);
const el = (tag, attrs = {}, ...children) => {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (k === "text") node.textContent = v;
    else node.setAttribute(k, v);
  }
  for (const c of children.flat()) if (c) node.append(c);
  return node;
};
const svgEl = (tag, attrs = {}) => {
  const node = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
  return node;
};
const fmt = (v, digits = 0) =>
  v === null || v === undefined || Number.isNaN(v) ? "—"
    : Number(v).toLocaleString("zh-CN", { maximumFractionDigits: digits, minimumFractionDigits: 0 });
const pct = (v) => `${(v * 100).toFixed(1)}%`;

async function api(path, opts) {
  const resp = await fetch(path, opts);
  if (!resp.ok) {
    const body = await resp.json().catch(() => ({}));
    throw new Error(body.error || `HTTP ${resp.status}`);
  }
  return resp.json();
}
const post = (path, body) =>
  api(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  });

// ---------------- 主题 ----------------
$("themeToggle").addEventListener("click", () => {
  const root = document.documentElement;
  const next = root.dataset.theme === "dark" ? "light" : "dark";
  root.dataset.theme = next;
  renderAll();
});

// ---------------- 场景 ----------------
async function loadScenarios() {
  state.scenarios = await api("/api/scenarios");
  const cfg = await api("/api/config");
  state.current = cfg.current;
  state.config = cfg.scenario;
  renderScenarioCards();
  renderScenarioDetail();
  renderCapacityPanel();
}

function renderScenarioCards() {
  const wrap = $("scenarioCards");
  wrap.replaceChildren();
  for (const s of state.scenarios) {
    const card = el("button", {
      class: "scn-card",
      role: "radio",
      "aria-checked": String(s.key === state.current),
      onclick: () => selectScenario(s.key),
    },
      el("span", { class: "name", text: s.title }),
      el("span", { class: "meta", text: `互动 ${(s.p_interactive * 100).toFixed(0)}% / 批量 ${((1 - s.p_interactive) * 100).toFixed(0)}%` }),
      el("span", { class: "meta", text: `W=${s.backend_workers} · C=${s.backend_connections} · 队列=${s.gateway_queue}` }),
    );
    wrap.append(card);
  }
}

async function selectScenario(key) {
  if (key === state.current) return;
  const cfg = await post("/api/config", { scenario: key });
  state.current = key;
  state.config = cfg.scenario;
  renderScenarioCards();
  renderScenarioDetail();
  renderCapacityPanel();
  renderAllCharts();
  renderRawTable();
}

function renderScenarioDetail() {
  const s = state.config;
  if (!s) return;
  const detail = $("scenarioDetail");
  detail.replaceChildren(
    el("div", { text: s.desc }),
    el("div", { class: "params" },
      tag(`互动服务时间 ${s.interactive_ms}ms`),
      tag(`批量服务时间 ${s.batch_ms}ms`),
      tag(`加权平均服务时间 ${s.mean_service_ms}ms`),
      tag(`后端 worker ${s.backend_workers} 槽`),
      tag(`后端连接 ${s.backend_connections} 槽`),
      tag(`网关队列 ${s.gateway_queue} 个位置`),
    ),
  );
}
function tag(text) { return el("span", { class: "tag", text }); }

// ---------------- 容量对照（错误假设 vs 真实测量） ----------------
function renderCapacityPanel() {
  const s = state.config;
  const panel = $("capacityPanel");
  if (!s) return;
  const summary = state.results[state.current];
  const measured = summary ? summary.capacity.measured_rps : null;

  const naiveDelta = deltaPill(s.naive.rps, measured);
  const analyticDelta = deltaPill(s.analytic.rps, measured);

  panel.replaceChildren(
    el("div", { class: "cap-grid" },
      capTile("naive", "① 错误假设（全按互动请求，只数 worker）", s.naive.rps,
        s.naive.formula, naiveDelta, s.naive.assumptions),
      capTile("analytic", "② 解析估算（按混合比例，考虑连接，仍假设零排队）", s.analytic.rps,
        s.analytic.formula, analyticDelta,
        `${s.analytic.assumptions}；worker 边界 ${s.analytic.worker_bound_rps} / 连接边界 ${s.analytic.connection_bound_rps} rps`),
      capTile("measured", "③ 真实测量（满足 SLO 的最高到达率 = 拐点）", measured,
        measured ? `SLO: p95 ≤ 500ms 且错误率 ≤ 1%` : "尚未扫描",
        null, measured ? `首个越限：${(summary.knee_slo.first_violation || {}).reasons || ["—"].join("；")}` : "点击下方“开始扫描”进行实测"),
    ),
    el("div", { class: "cap-hero", text: heroText(s, summary) }),
  );
}

function capTile(kind, label, value, formula, delta, assumption) {
  return el("div", { class: `cap-tile ${kind}` },
    el("div", { class: "label", text: label }),
    el("div", { class: "value" },
      document.createTextNode(value === null ? "待测量" : fmt(value, 1)),
      value === null ? null : el("span", { class: "unit", text: " rps" }),
    ),
    el("div", { class: "formula", text: formula }),
    delta ? el("div", { class: `delta ${delta.cls}`, text: delta.text }) : null,
    el("div", { class: "assume-note", text: assumption }),
  );
}

function deltaPill(estimate, measured) {
  if (measured === null || measured === 0) return null;
  const errorPct = (estimate - measured) / measured * 100;
  if (Math.abs(errorPct) <= 10) {
    return { cls: "near", text: `与实测偏差 ${errorPct >= 0 ? "+" : ""}${errorPct.toFixed(1)}%（基本吻合）` };
  }
  return {
    cls: "over",
    text: `高估 ${errorPct.toFixed(1)}%（估算的 ${(estimate / measured).toFixed(2)} 倍）`,
  };
}

function heroText(s, summary) {
  if (!summary) {
    return `当前 naive 公式认为容量有 ${fmt(s.naive.rps, 1)} rps——它假设每个请求都只花 ${s.interactive_ms}ms。`
      + `但本场景有 ${((1 - s.p_interactive) * 100).toFixed(0)}% 的批量请求（每个 ${s.batch_ms}ms），`
      + `跑完扫描看真实拐点会低多少。`;
  }
  const c = summary.capacity;
  return `实测拐点 ${fmt(c.measured_rps)} rps。naive 估算 ${fmt(c.naive.rps, 1)} rps（高估 ${c.naive_vs_measured.error_pct}%），`
    + `解析估算 ${fmt(c.analytic.rps, 1)} rps（偏差 ${c.analytic_vs_measured.error_pct}%，仍忽略排队等待）。`
    + `几何拐点出现在 ${summary.knee_geometric.knee_rate_rps} rps，是延迟开始加速恶化、但 SLO 尚未越线的预警位置。`;
}

// ---------------- 扫描控制 ----------------
$("runBtn").addEventListener("click", startSweep);

async function startSweep() {
  let rates;
  try {
    rates = $("ratesInput").value.split(",").map((x) => Number(x.trim())).filter((x) => x > 0);
    if (rates.length < 3) throw new Error("至少需要 3 个档位");
  } catch (e) {
    $("runMessage").textContent = `到达率档位解析失败：${e.message}`;
    return;
  }
  const params = {
    scenario: state.current,
    rates,
    duration: Number($("durationInput").value),
    warmup: Number($("warmupInput").value),
    seed: Number($("seedInput").value),
    save_trace: true,
  };
  $("runBtn").disabled = true;
  $("runMessage").textContent = "";
  try {
    const r = await post("/api/sweep", params);
    $("progressWrap").hidden = false;
    pollJob();
  } catch (e) {
    $("runMessage").textContent = `启动失败：${e.message}`;
    $("runBtn").disabled = false;
  }
}

async function pollJob() {
  clearTimeout(state.pollTimer);
  const job = await api("/api/job");
  const pctDone = job.progress.total ? (job.progress.done / job.progress.total) * 100 : 0;
  $("progressFill").style.width = `${pctDone}%`;
  $("progressText").textContent =
    `档位 ${job.progress.done}/${job.progress.total}` +
    (job.progress.rate ? `（当前 ${job.progress.rate} rps）` : "");
  if (job.state === "running") {
    state.pollTimer = setTimeout(pollJob, 600);
    return;
  }
  $("runBtn").disabled = false;
  if (job.state === "done") {
    $("progressText").textContent = `完成，用时 ${(job.elapsed_ms / 1000).toFixed(1)} 秒`;
    const all = await api("/api/results");
    state.results = all;
    renderCapacityPanel();
    renderAllCharts();
    renderRawTable();
    renderCompareTable();
  } else {
    $("runMessage").textContent = `扫描出错：${job.message}`;
  }
}

// ---------------- SVG 图表基元 ----------------
const CHART = { w: 560, h: 300, ml: 56, mr: 18, mt: 18, mb: 42 };

function niceTicks(max, count = 5) {
  if (max <= 0) return [0];
  const raw = max / count;
  const mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const norm = raw / mag;
  const step = (norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 5 ? 5 : 10) * mag;
  const ticks = [];
  for (let v = 0; v <= max + step * 0.001; v += step) ticks.push(Number(v.toFixed(6)));
  return ticks;
}

function makeSvg(w, h) {
  const svg = svgEl("svg", { viewBox: `0 0 ${w} ${h}`, role: "img" });
  return svg;
}

/**
 * 多序列折线图。
 * series: [{ key, label, color, values, dashed? }]
 * xValues: 共享 x（到达率）；refLines: [{ y, label, color }]；xMark: 拐点竖线
 */
function lineChart(container, { xValues, series, yLabel, refLines = [], xMark = null, xMarkLabel = "" }) {
  const { w, h, ml, mr, mt, mb } = CHART;
  const iw = w - ml - mr, ih = h - mt - mb;
  const yMax = Math.max(
    ...series.flatMap((s) => s.values).filter((v) => v !== null),
    ...refLines.map((r) => r.y), 1,
  );
  const yTicks = niceTicks(yMax);
  const yTop = yTicks[yTicks.length - 1];
  const xMin = Math.min(...xValues), xMax = Math.max(...xValues);
  const X = (x) => ml + (xMax === xMin ? iw / 2 : (x - xMin) / (xMax - xMin) * iw);
  const Y = (y) => mt + ih - (y / yTop) * ih;

  const svg = makeSvg(w, h);
  // 网格 + y 轴刻度
  for (const t of yTicks) {
    svg.append(svgEl("line", { class: "grid-line", x1: ml, x2: ml + iw, y1: Y(t), y2: Y(t) }));
    const txt = svgEl("text", { class: "tick-text", x: ml - 7, y: Y(t) + 3.5, "text-anchor": "end" });
    txt.textContent = fmt(t);
    svg.append(txt);
  }
  // x 轴刻度
  for (const x of xValues) {
    const txt = svgEl("text", { class: "tick-text", x: X(x), y: mt + ih + 16, "text-anchor": "middle" });
    txt.textContent = fmt(x);
    svg.append(txt);
  }
  svg.append(svgEl("line", { class: "axis-line", x1: ml, x2: ml + iw, y1: mt + ih, y2: mt + ih }));
  const yl = svgEl("text", { class: "axis-label", x: 14, y: mt + ih / 2, transform: `rotate(-90 14 ${mt + ih / 2})`, "text-anchor": "middle" });
  yl.textContent = yLabel;
  svg.append(yl);
  const xl = svgEl("text", { class: "axis-label", x: ml + iw / 2, y: h - 6, "text-anchor": "middle" });
  xl.textContent = "到达率 (rps)";
  svg.append(xl);

  // 参考横线（如 SLO 250ms）
  for (const r of refLines) {
    if (r.y > yTop) continue;
    svg.append(svgEl("line", { class: "ref-line", x1: ml, x2: ml + iw, y1: Y(r.y), y2: Y(r.y), stroke: r.color || "var(--critical)" }));
    const t = svgEl("text", { class: "ref-text", x: ml + iw, y: Y(r.y) - 4, "text-anchor": "end", fill: r.color || "var(--critical)" });
    t.textContent = r.label;
    svg.append(t);
  }
  // 拐点竖线
  if (xMark !== null && xMark >= xMin) {
    svg.append(svgEl("line", { class: "knee-line", x1: X(xMark), x2: X(xMark), y1: mt, y2: mt + ih }));
    const t = svgEl("text", { class: "knee-text", x: X(xMark) + 4, y: mt + 11 });
    t.textContent = xMarkLabel || `拐点 ${xMark}`;
    svg.append(t);
  }

  // 序列折线 + 端点
  for (const s of series) {
    const pts = s.values.map((v, i) => [X(xValues[i]), Y(v)]);
    const d = pts.map((p, i) => `${i === 0 ? "M" : "L"}${p[0].toFixed(1)},${p[1].toFixed(1)}`).join(" ");
    svg.append(svgEl("path", {
      class: "series-line", d, stroke: s.color,
      "stroke-dasharray": s.dashed ? "5 4" : null,
    }));
    for (const [px, py] of pts) {
      svg.append(svgEl("circle", { class: "series-dot", cx: px, cy: py, r: 4, fill: s.color }));
    }
  }

  // 十字线 + tooltip 命中层
  const cross = svgEl("line", { class: "crosshair", y1: mt, y2: mt + ih, visibility: "hidden" });
  svg.append(cross);
  const hit = svgEl("rect", { class: "hit-rect", x: ml, y: mt, width: iw, height: ih });
  svg.append(hit);
  hit.addEventListener("pointermove", (ev) => {
    const rect = svg.getBoundingClientRect();
    const sx = ((ev.clientX - rect.left) / rect.width) * w;
    let idx = 0, best = Infinity;
    xValues.forEach((x, i) => {
      const d = Math.abs(X(x) - sx);
      if (d < best) { best = d; idx = i; }
    });
    cross.setAttribute("x1", X(xValues[idx]));
    cross.setAttribute("x2", X(xValues[idx]));
    cross.setAttribute("visibility", "visible");
    showTooltip(ev.clientX, ev.clientY, {
      title: `到达率 ${fmt(xValues[idx])} rps`,
      rows: series.map((s) => ({ label: s.label, color: s.color, value: s.fmt ? s.fmt(s.values[idx]) : fmt(s.values[idx], 1) })),
    });
  });
  hit.addEventListener("pointerleave", () => {
    cross.setAttribute("visibility", "hidden");
    hideTooltip();
  });

  // 图例（>=2 序列必须有）
  const legend = el("div", { class: "legend" },
    series.map((s) => el("span", { class: "legend-item" },
      el("span", { class: "legend-key", style: `border-color:${s.color};color:${s.color}` }),
      document.createTextNode(s.label))),
  );
  container.replaceChildren(svg, legend);
}

/** 堆叠柱状图：每根柱按延迟分层分段，段间 2px surface gap。 */
function stackedBarChart(container, { xValues, layers, yLabel }) {
  const { w, h, ml, mr, mt, mb } = CHART;
  const iw = w - ml - mr, ih = h - mt - mb;
  const totals = xValues.map((_, i) => layers.reduce((sum, l) => sum + l.values[i], 0));
  const yTicks = niceTicks(Math.max(...totals, 1));
  const yTop = yTicks[yTicks.length - 1];
  const band = iw / xValues.length;
  const barW = Math.min(24, band * 0.62);
  const X0 = (i) => ml + i * band + (band - barW) / 2;
  const Y = (y) => mt + ih - (y / yTop) * ih;
  const GAP = 2;

  const svg = makeSvg(w, h);
  for (const t of yTicks) {
    svg.append(svgEl("line", { class: "grid-line", x1: ml, x2: ml + iw, y1: Y(t), y2: Y(t) }));
    const txt = svgEl("text", { class: "tick-text", x: ml - 7, y: Y(t) + 3.5, "text-anchor": "end" });
    txt.textContent = fmt(t);
    svg.append(txt);
  }
  xValues.forEach((x, i) => {
    const txt = svgEl("text", { class: "tick-text", x: X0(i) + barW / 2, y: mt + ih + 16, "text-anchor": "middle" });
    txt.textContent = fmt(x);
    svg.append(txt);
  });
  svg.append(svgEl("line", { class: "axis-line", x1: ml, x2: ml + iw, y1: mt + ih, y2: mt + ih }));
  const yl = svgEl("text", { class: "axis-label", x: 14, y: mt + ih / 2, transform: `rotate(-90 14 ${mt + ih / 2})`, "text-anchor": "middle" });
  yl.textContent = yLabel;
  svg.append(yl);

  xValues.forEach((_, i) => {
    let acc = 0;
    for (const layer of layers) {
      const v = layer.values[i];
      if (v <= 0) continue;
      const y1 = Y(acc + v), y0 = Y(acc);
      const segH = Math.max(0, y0 - y1 - GAP); // 2px surface gap
      svg.append(svgEl("rect", {
        x: X0(i), y: y1, width: barW, height: segH,
        fill: layer.color, rx: 0,
        "data-layer": layer.key, "data-idx": i,
      }));
      acc += v;
    }
  });

  // 每根柱一个命中区（>=24px），tooltip 列出全部分层
  const hitLayer = svgEl("g");
  xValues.forEach((x, i) => {
    const r = svgEl("rect", { x: X0(i) - 3, y: mt, width: barW + 6, height: ih, fill: "transparent" });
    r.addEventListener("pointermove", (ev) => {
      showTooltip(ev.clientX, ev.clientY, {
        title: `到达率 ${fmt(xValues[i])} rps · 总均值 ${fmt(totals[i], 1)}ms`,
        rows: layers.map((l) => ({ label: l.label, color: l.color, rect: true, value: `${fmt(l.values[i], 1)} ms` })),
      });
    });
    r.addEventListener("pointerleave", hideTooltip);
    hitLayer.append(r);
  });
  svg.append(hitLayer);

  const legend = el("div", { class: "legend" },
    layers.map((l) => el("span", { class: "legend-item" },
      el("span", { class: "legend-key rect", style: `background:${l.color}` }),
      document.createTextNode(l.label))),
  );
  container.replaceChildren(svg, legend);
}

// ---------------- tooltip ----------------
const tooltip = $("chartTooltip");
function showTooltip(clientX, clientY, { title, rows }) {
  tooltip.replaceChildren();
  tooltip.append(el("div", { class: "tt-title", text: title }));
  for (const r of rows) {
    const row = el("div", { class: "tt-row" },
      el("span", { class: `tt-key ${r.rect ? "rect" : ""}`, style: `${r.rect ? "background" : "border-color"}:${r.color}` }),
      el("span", { text: r.label }),
      el("span", { class: "tt-val", text: r.value }),
    );
    tooltip.append(row);
  }
  tooltip.style.display = "block";
  const pad = 14;
  const tw = tooltip.offsetWidth, th = tooltip.offsetHeight;
  let left = clientX + pad, top = clientY + pad;
  if (left + tw > window.innerWidth - 8) left = clientX - tw - pad;
  if (top + th > window.innerHeight - 8) top = clientY - th - pad;
  tooltip.style.left = `${left}px`;
  tooltip.style.top = `${top}px`;
}
function hideTooltip() { tooltip.style.display = "none"; }

// ---------------- 图表渲染 ----------------
function renderAllCharts() {
  const summary = state.results[state.current];
  if (!summary) {
    emptyChart("latencyChart", "运行扫描后展示 p50/p95/p99 延迟曲线与 SLO 线");
    emptyChart("throughputChart", "运行扫描后展示成功吞吐与错误率");
    emptyChart("breakdownChart", "运行扫描后展示队列/连接池/后端的延迟分层");
    $("latencyNote").textContent = "";
    $("throughputNote").textContent = "";
    return;
  }
  const lv = summary.levels;
  const xs = lv.map((d) => d.rate);
  const C = {
    blue: "var(--s1)", orange: "var(--s2)", aqua: "var(--s3)",
    yellow: "var(--s4)", violet: "var(--s5)",
  };

  // 图1：延迟分位线
  lineChart($("latencyChart"), {
    xValues: xs,
    series: [
      { key: "p50", label: "p50 延迟", color: C.aqua, values: lv.map((d) => d.p50_ms) },
      { key: "p95", label: "p95 延迟", color: C.blue, values: lv.map((d) => d.p95_ms) },
      { key: "p99", label: "p99 延迟", color: C.orange, values: lv.map((d) => d.p99_ms) },
    ],
    yLabel: "延迟 (ms)",
    refLines: [
      { y: 250, label: "互动参考线 p95 250ms", color: "var(--s4)" },
      { y: 500, label: "正式 SLO p95 ≤ 500ms", color: "var(--critical)" },
    ],
    xMark: summary.knee_slo.knee_rate_rps,
    xMarkLabel: `实测拐点 ${summary.knee_slo.knee_rate_rps} rps`,
  });
  const gk = summary.knee_geometric;
  $("latencyNote").textContent =
    `SLO 拐点 ${summary.knee_slo.knee_rate_rps} rps；几何拐点 ${gk.knee_rate_rps} rps（该处 p95=${gk.p95_at_knee_ms}ms，延迟开始加速）。`;

  // 图2：吞吐（成功 rps）+ 错误率（双度量不同量纲 → 拆成两条线共图但各自百分比标注，
  // 严格单轴：错误率用 0–100% 独立面板不合适，这里用两张小卡同图不同单位会违反单轴规则，
  // 因此拆为：左轴只画 rps，错误率画成下方百分比折线不可同图——改为两个独立容器同卡上下排列）。
  renderThroughput(lv, xs, summary);

  // 图3：延迟分解堆叠柱（5 层，颜色固定跟随实体）
  stackedBarChart($("breakdownChart"), {
    xValues: xs,
    yLabel: "平均延迟 (ms)",
    layers: [
      { key: "queue", label: "网关队列等待", color: C.orange, values: lv.map((d) => d.breakdown.queue_ms) },
      { key: "pool", label: "连接池等待（连接瓶颈）", color: C.yellow, values: lv.map((d) => d.breakdown.pool_ms) },
      { key: "be_conn", label: "后端连接槽获取", color: C.violet, values: lv.map((d) => d.breakdown.be_conn_ms) },
      { key: "be_wait", label: "后端等 worker", color: C.aqua, values: lv.map((d) => d.breakdown.be_wait_ms) },
      { key: "be_service", label: "后端实际服务", color: C.blue, values: lv.map((d) => d.breakdown.be_service_ms) },
    ],
  });
}

function renderThroughput(lv, xs, summary) {
  // 单轴规则：rps 与错误率量纲不同，用上下两个同宽 SVG 小图，共享 x 轴语义。
  const wrap = $("throughputChart");
  const top = el("div");
  const bottom = el("div");
  lineChart(top, {
    xValues: xs,
    series: [
      { key: "offered", label: "施加到达 rps", color: "var(--s4)", dashed: true, values: lv.map((d) => d.offered_rps) },
      { key: "success", label: "成功吞吐 rps", color: "var(--s1)", values: lv.map((d) => d.success_rps) },
    ],
    yLabel: "rps",
    xMark: summary.knee_slo.knee_rate_rps,
    xMarkLabel: `拐点 ${summary.knee_slo.knee_rate_rps}`,
  });
  lineChart(bottom, {
    xValues: xs,
    series: [
      { key: "err", label: "错误率（503/504/超时/调度丢弃）", color: "var(--critical)", values: lv.map((d) => d.error_rate * 100), fmt: (v) => `${v.toFixed(1)}%` },
    ],
    yLabel: "错误率 (%)",
    refLines: [{ y: 1, label: "SLO 错误率 ≤ 1%", color: "var(--critical)" }],
  });
  wrap.replaceChildren(top, bottom);
  const peak = Math.max(...lv.map((d) => d.success_rps));
  $("throughputNote").textContent =
    `峰值成功吞吐 ${fmt(peak, 1)} rps；开环下施加率继续上升而成功吞吐走平，差值即为被队列/连接层拒绝的请求。`;
}

function emptyChart(id, text) {
  const wrap = $(id);
  const svg = makeSvg(CHART.w, CHART.h);
  const t = svgEl("text", {
    x: CHART.w / 2, y: CHART.h / 2, "text-anchor": "middle",
    class: "tick-text", "font-size": 13,
  });
  t.textContent = text;
  svg.append(t);
  wrap.replaceChildren(svg);
}

// ---------------- 表格 ----------------
function renderRawTable() {
  const tbody = $("rawTable").querySelector("tbody");
  const summary = state.results[state.current];
  if (!summary) {
    tbody.replaceChildren(el("tr", {}, el("td", { colspan: 14, class: "muted", text: "当前场景还没有扫描结果。" })));
    return;
  }
  tbody.replaceChildren(...summary.levels.map((d) => {
    const b = d.breakdown;
    return el("tr", {},
      cell(d.rate), cell(d.success_rps, 1),
      el("td", { text: pct(d.error_rate), style: d.error_rate > 0.01 ? "color:var(--critical);font-weight:600" : "" }),
      cell(d.sched_drops),
      cell(d.mean_ms, 1), cell(d.p50_ms, 1), cell(d.p95_ms, 1), cell(d.p99_ms, 1),
      cell(b.queue_ms, 1), cell(b.pool_ms, 1), cell(b.be_conn_ms, 1), cell(b.be_wait_ms, 1), cell(b.be_service_ms, 1),
      el("td", {}, el("span", { class: `slo-pill ${d.slo_ok ? "ok" : "bad"}`, text: d.slo_ok ? "达标" : "越限" })),
    );
  }));
}
function cell(v, digits = 0) { return el("td", { text: fmt(v, digits) }); }

function renderCompareTable() {
  const tbody = $("compareTable").querySelector("tbody");
  const keys = Object.keys(state.results);
  if (!keys.length) return;
  const scnMap = Object.fromEntries(state.scenarios.map((s) => [s.key, s]));
  tbody.replaceChildren(...keys.map((key) => {
    const r = state.results[key];
    const p = r.scenario_params;
    const c = r.capacity;
    const reasons = (r.knee_slo.first_violation || {}).reasons;
    const naiveErr = c.naive_vs_measured.error_pct;
    return el("tr", {},
      el("td", { text: scnMap[key]?.title || key, style: "font-weight:600" }),
      el("td", { text: `${(p.p_interactive * 100).toFixed(0)}/${((1 - p.p_interactive) * 100).toFixed(0)}` }),
      cell(p.backend_workers), cell(p.backend_connections),
      cell(c.naive.rps, 1), cell(c.analytic.rps, 1), cell(c.measured_rps),
      el("td", { text: `${naiveErr > 0 ? "+" : ""}${naiveErr}%`, style: Math.abs(naiveErr) > 10 ? "color:var(--critical);font-weight:600" : "color:var(--good-text)" }),
      el("td", { text: c.analytic.bottleneck === "connection" ? "连接" : "worker" }),
      el("td", { class: "small", text: reasons ? reasons.join("；") : "全部档位达标" }),
    );
  }));
}

// ---------------- 初始化 ----------------
function renderAll() {
  renderScenarioCards();
  renderScenarioDetail();
  renderCapacityPanel();
  renderAllCharts();
  renderRawTable();
  renderCompareTable();
}

(async function init() {
  try {
    await loadScenarios();
    state.results = await api("/api/results");
    renderAll();
  } catch (e) {
    $("runMessage").textContent = `初始化失败：${e.message}`;
  }
})();
