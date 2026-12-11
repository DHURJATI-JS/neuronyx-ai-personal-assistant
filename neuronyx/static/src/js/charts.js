// SVG charts for spreadsheet insights (scatter + fit, time line, ranked bars, histogram).
// Built with createElementNS only (Trusted Types safe), no regex, no chart library.
// Follows the dataviz method: one validated data hue (#1793d1) + one reference hue (#e76624),
// thin marks, hairline grid, selective labels, hover/focus tooltips, and a table view for every chart.
import { h } from "./core.js";

const NS = "http://www.w3.org/2000/svg";
// Colours are theme variables (set through CSSOM, which the CSP allows) so a chart that is already on
// screen recolours itself when the UI switches between dark and light.
const C = {
  surface: "var(--color-panel)",
  data: "var(--color-arch)",
  dataHover: "var(--color-arch2)",
  ref: "var(--nyx-chart-ref, #e76624)",
  grid: "var(--color-line)",
  axis: "var(--color-line2)",
  ink: "var(--color-fg)",
  ink2: "var(--color-dim)",
};
const W = 640;
const MARGIN = { top: 14, right: 26, bottom: 42, left: 64 };

function s(tag, attrs = {}, ...children) {
  const el = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null || v === false) continue;
    if ((k === "fill" || k === "stroke") && typeof v === "string" && v.startsWith("var(")) el.style.setProperty(k, v);
    else el.setAttribute(k, String(v));
  }
  for (const child of children.flat()) if (child) el.append(child);
  return el;
}

function text(x, y, value, attrs = {}) {
  const node = s("text", { x, y, fill: C.ink2, "font-size": 11, ...attrs });
  node.textContent = String(value);
  return node;
}

// ------------------------------------------------------------------ numbers
export function niceTicks(min, max, count = 5) {
  if (!Number.isFinite(min) || !Number.isFinite(max)) return [0, 1];
  if (min === max) {
    const pad = Math.abs(min) * 0.1 || 1;
    min -= pad;
    max += pad;
  }
  const span = niceNum(max - min, false);
  const step = niceNum(span / Math.max(1, count - 1), true);
  const lo = Math.floor(min / step) * step;
  const hi = Math.ceil(max / step) * step;
  const ticks = [];
  for (let v = lo; v <= hi + step / 2; v += step) ticks.push(Math.round(v / step) * step);
  return ticks;
}

function niceNum(range, round) {
  const exponent = Math.floor(Math.log10(range || 1));
  const fraction = range / Math.pow(10, exponent);
  let nice;
  if (round) nice = fraction < 1.5 ? 1 : fraction < 3 ? 2 : fraction < 7 ? 5 : 10;
  else nice = fraction <= 1 ? 1 : fraction <= 2 ? 2 : fraction <= 5 ? 5 : 10;
  return nice * Math.pow(10, exponent);
}

export function fmtNumber(value, { compact = null } = {}) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "–";
  const v = Number(value);
  const abs = Math.abs(v);
  if (compact === true || (compact === null && abs >= 10000)) {
    if (abs >= 1e9) return (v / 1e9).toFixed(abs >= 1e10 ? 0 : 1) + "B";
    if (abs >= 1e6) return (v / 1e6).toFixed(abs >= 1e7 ? 0 : 1) + "M";
    if (abs >= 1e3) return (v / 1e3).toFixed(abs >= 1e4 ? 0 : 1) + "K";
  }
  if (abs >= 100 || Number.isInteger(v)) return Math.round(v).toLocaleString();
  if (abs >= 1) return v.toLocaleString(undefined, { maximumFractionDigits: 2 });
  return v.toPrecision(3);
}

function fmtDate(ms, period) {
  const d = new Date(ms);
  if (period === "year") return String(d.getFullYear());
  if (period === "month") return d.toLocaleDateString(undefined, { month: "short", year: "2-digit" });
  return d.toLocaleDateString(undefined, { day: "numeric", month: "short" });
}

function linear(d0, d1, r0, r1) {
  const span = d1 - d0 || 1;
  return (v) => r0 + ((v - d0) / span) * (r1 - r0);
}

// ------------------------------------------------------------------ chrome
function frame(spec, height) {
  const svg = s("svg", { viewBox: `0 0 ${W} ${height}`, class: "block h-auto w-full", role: "img", tabindex: "0", "aria-label": `${spec.title}. ${spec.subtitle || ""}` });
  const tip = h("div", { class: "nyx-chart-tip", hidden: true, role: "status" });
  return { svg, tip };
}

function yAxis(svg, ticks, y, x0, x1, label) {
  for (const t of ticks) {
    const py = y(t);
    svg.append(s("line", { x1: x0, x2: x1, y1: py, y2: py, stroke: C.grid, "stroke-width": 1 }));
    svg.append(text(x0 - 8, py + 4, fmtNumber(t, { compact: Math.abs(ticks[ticks.length - 1]) >= 10000 }), { "text-anchor": "end", class: "tabular-nums" }));
  }
  const title = text(14, (y(ticks[0]) + y(ticks[ticks.length - 1])) / 2, label, { transform: `rotate(-90 14 ${(y(ticks[0]) + y(ticks[ticks.length - 1])) / 2})`, "text-anchor": "middle" });
  svg.append(title);
}

function xTitle(svg, height, label) {
  svg.append(text((MARGIN.left + W - MARGIN.right) / 2, height - 6, label, { "text-anchor": "middle" }));
}

function showTip(tip, svg, px, py, value, label) {
  tip.replaceChildren(h("strong", { class: "block text-[13px] text-fg tabular-nums" }, value), h("span", { class: "text-[11px] text-dim" }, label));
  tip.hidden = false;
  const box = svg.getBoundingClientRect();
  const scale = box.width / W;
  const left = Math.min(box.width - 150, Math.max(0, px * scale + 12));
  tip.style.left = `${left}px`;
  tip.style.top = `${Math.max(0, py * scale - 44)}px`;
}

function keyNav(svg, count, onIndex) {
  let index = -1;
  svg.addEventListener("keydown", (event) => {
    if (event.key !== "ArrowRight" && event.key !== "ArrowLeft") return;
    event.preventDefault();
    index = event.key === "ArrowRight" ? Math.min(count - 1, index + 1) : Math.max(0, index - 1);
    onIndex(index);
  });
}

// ------------------------------------------------------------------ charts
function scatter(spec) {
  const height = 320;
  const { svg, tip } = frame(spec, height);
  const pts = (spec.points || []).filter((p) => Number.isFinite(p[0]) && Number.isFinite(p[1]));
  const xs = pts.map((p) => p[0]);
  const ys = pts.map((p) => p[1]);
  const xt = niceTicks(Math.min(...xs), Math.max(...xs));
  const yt = niceTicks(Math.min(...ys), Math.max(...ys));
  const x = linear(xt[0], xt[xt.length - 1], MARGIN.left, W - MARGIN.right);
  const y = linear(yt[0], yt[yt.length - 1], height - MARGIN.bottom, MARGIN.top);
  yAxis(svg, yt, y, MARGIN.left, W - MARGIN.right, spec.y.label);
  for (const t of xt) svg.append(text(x(t), height - MARGIN.bottom + 16, fmtNumber(t), { "text-anchor": "middle", class: "tabular-nums" }));
  svg.append(s("line", { x1: MARGIN.left, x2: W - MARGIN.right, y1: height - MARGIN.bottom, y2: height - MARGIN.bottom, stroke: C.axis }));
  xTitle(svg, height, spec.x.label);
  const dots = pts.map((p) => s("circle", { cx: x(p[0]), cy: y(p[1]), r: 4, fill: C.data, stroke: C.surface, "stroke-width": 2 }));
  dots.forEach((dot) => svg.append(dot));
  if (spec.trend && Number.isFinite(spec.trend.slope)) {
    const x0 = xt[0];
    const x1 = xt[xt.length - 1];
    const clampY = (v) => Math.min(yt[yt.length - 1], Math.max(yt[0], v));
    svg.append(s("line", { x1: x(x0), y1: y(clampY(spec.trend.intercept + spec.trend.slope * x0)), x2: x(x1), y2: y(clampY(spec.trend.intercept + spec.trend.slope * x1)),
      stroke: C.ref, "stroke-width": 2, "stroke-linecap": "round" }));
  }
  const ring = s("circle", { r: 7, fill: "none", stroke: C.dataHover, "stroke-width": 2, visibility: "hidden" });
  svg.append(ring);
  const focus = (index) => {
    const p = pts[index];
    if (!p) return;
    ring.setAttribute("cx", x(p[0]));
    ring.setAttribute("cy", y(p[1]));
    ring.setAttribute("visibility", "visible");
    showTip(tip, svg, x(p[0]), y(p[1]), `${spec.y.label}: ${fmtNumber(p[1])}`, `${spec.x.label}: ${fmtNumber(p[0])}`);
  };
  const overlay = s("rect", { x: MARGIN.left, y: MARGIN.top, width: W - MARGIN.left - MARGIN.right, height: height - MARGIN.top - MARGIN.bottom, fill: "transparent" });
  overlay.addEventListener("pointermove", (event) => {
    const box = svg.getBoundingClientRect();
    const scale = W / box.width;
    const px = (event.clientX - box.left) * scale;
    const py = (event.clientY - box.top) * scale;
    let best = -1;
    let bestDist = 24 * scale;
    pts.forEach((p, i) => {
      const d = Math.hypot(x(p[0]) - px, y(p[1]) - py);
      if (d < bestDist) {
        bestDist = d;
        best = i;
      }
    });
    if (best >= 0) focus(best);
    else {
      ring.setAttribute("visibility", "hidden");
      tip.hidden = true;
    }
  });
  overlay.addEventListener("pointerleave", () => {
    ring.setAttribute("visibility", "hidden");
    tip.hidden = true;
  });
  svg.append(overlay);
  keyNav(svg, pts.length, focus);
  svg.addEventListener("blur", () => {
    tip.hidden = true;
  });
  const legend = [{ label: "data points", mark: "dot", color: C.data }];
  if (spec.trend) legend.push({ label: "least-squares fit", mark: "line", color: C.ref });
  const table = [[spec.x.label, spec.y.label], ...pts.map((p) => [fmtNumber(p[0]), fmtNumber(p[1])])];
  return { svg, tip, legend, table };
}

function line(spec) {
  const height = 300;
  const { svg, tip } = frame(spec, height);
  const isTime = spec.x.kind === "time";
  const pts = (spec.points || []).map((p) => [isTime ? Date.parse(p[0]) : Number(p[0]), Number(p[1])]).filter((p) => Number.isFinite(p[0]) && Number.isFinite(p[1]));
  const ys = pts.map((p) => p[1]);
  const yt = niceTicks(Math.min(0, ...ys) < 0 ? Math.min(...ys) : Math.min(...ys, 0), Math.max(...ys));
  const x = linear(pts[0][0], pts[pts.length - 1][0], MARGIN.left, W - MARGIN.right);
  const y = linear(yt[0], yt[yt.length - 1], height - MARGIN.bottom, MARGIN.top);
  yAxis(svg, yt, y, MARGIN.left, W - MARGIN.right, spec.y.label);
  svg.append(s("line", { x1: MARGIN.left, x2: W - MARGIN.right, y1: y(yt[0]), y2: y(yt[0]), stroke: C.axis }));
  const tickCount = Math.min(6, pts.length);
  for (let i = 0; i < tickCount; i += 1) {
    const p = pts[Math.round((i * (pts.length - 1)) / Math.max(1, tickCount - 1))];
    svg.append(text(x(p[0]), height - MARGIN.bottom + 16, isTime ? fmtDate(p[0], spec.period) : fmtNumber(p[0]), { "text-anchor": "middle" }));
  }
  xTitle(svg, height, spec.x.label);
  const path = pts.map((p, i) => `${i ? "L" : "M"}${x(p[0]).toFixed(1)},${y(p[1]).toFixed(1)}`).join(" ");
  const base = y(yt[0]).toFixed(1);
  svg.append(s("path", { d: `${path} L${x(pts[pts.length - 1][0]).toFixed(1)},${base} L${x(pts[0][0]).toFixed(1)},${base} Z`, fill: C.data, "fill-opacity": 0.1 }));
  svg.append(s("path", { d: path, fill: "none", stroke: C.data, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" }));
  const last = pts[pts.length - 1];
  svg.append(s("circle", { cx: x(last[0]), cy: y(last[1]), r: 4, fill: C.data, stroke: C.surface, "stroke-width": 2 }));
  svg.append(text(Math.min(W - 4, x(last[0]) + 2), y(last[1]) - 10, fmtNumber(last[1]), { "text-anchor": "end", fill: C.ink, "font-weight": 700, class: "tabular-nums" }));
  const cross = s("line", { y1: MARGIN.top, y2: height - MARGIN.bottom, stroke: C.ink2, "stroke-width": 1, visibility: "hidden" });
  const marker = s("circle", { r: 5, fill: C.dataHover, stroke: C.surface, "stroke-width": 2, visibility: "hidden" });
  svg.append(cross, marker);
  const focus = (index) => {
    const p = pts[index];
    if (!p) return;
    cross.setAttribute("x1", x(p[0]));
    cross.setAttribute("x2", x(p[0]));
    marker.setAttribute("cx", x(p[0]));
    marker.setAttribute("cy", y(p[1]));
    cross.setAttribute("visibility", "visible");
    marker.setAttribute("visibility", "visible");
    showTip(tip, svg, x(p[0]), y(p[1]), `${fmtNumber(p[1])}`, `${spec.y.label} · ${isTime ? new Date(p[0]).toLocaleDateString() : fmtNumber(p[0])}`);
  };
  const overlay = s("rect", { x: MARGIN.left, y: MARGIN.top, width: W - MARGIN.left - MARGIN.right, height: height - MARGIN.top - MARGIN.bottom, fill: "transparent" });
  overlay.addEventListener("pointermove", (event) => {
    const box = svg.getBoundingClientRect();
    const px = (event.clientX - box.left) * (W / box.width);
    let best = 0;
    pts.forEach((p, i) => {
      if (Math.abs(x(p[0]) - px) < Math.abs(x(pts[best][0]) - px)) best = i;
    });
    focus(best);
  });
  overlay.addEventListener("pointerleave", () => {
    cross.setAttribute("visibility", "hidden");
    marker.setAttribute("visibility", "hidden");
    tip.hidden = true;
  });
  svg.append(overlay);
  keyNav(svg, pts.length, focus);
  const table = [[spec.x.label, spec.y.label], ...pts.map((p) => [isTime ? new Date(p[0]).toLocaleDateString() : fmtNumber(p[0]), fmtNumber(p[1])])];
  return { svg, tip, legend: [], table };
}

function bars(spec) {
  const cats = spec.categories || [];
  const vals = (spec.values || []).map(Number);
  const band = 30;
  const height = MARGIN.top + cats.length * band + 34;
  const left = 150;
  const { svg, tip } = frame(spec, height);
  const max = Math.max(...vals, 0);
  const ticks = niceTicks(0, max, 5);
  const x = linear(0, ticks[ticks.length - 1], left, W - MARGIN.right - 56);
  for (const t of ticks) {
    svg.append(s("line", { x1: x(t), x2: x(t), y1: MARGIN.top, y2: height - 30, stroke: C.grid }));
    svg.append(text(x(t), height - 12, fmtNumber(t, { compact: max >= 10000 }), { "text-anchor": "middle", class: "tabular-nums" }));
  }
  svg.append(s("line", { x1: left, x2: left, y1: MARGIN.top, y2: height - 30, stroke: C.axis }));
  const thick = Math.min(24, band - 2 - 6);
  cats.forEach((cat, i) => {
    const cy = MARGIN.top + i * band + band / 2;
    const value = vals[i];
    const w = Math.max(0, x(value) - left);
    const r = Math.min(4, w / 2);
    const top = cy - thick / 2;
    const d = `M${left},${top} H${left + w - r} Q${left + w},${top} ${left + w},${top + r} V${top + thick - r} Q${left + w},${top + thick} ${left + w - r},${top + thick} H${left} Z`;
    const bar = s("path", { d, fill: C.data, tabindex: "0", role: "img", "aria-label": `${cat}: ${fmtNumber(value)}` });
    const label = cat.length > 20 ? cat.slice(0, 19) + "…" : cat;
    svg.append(text(left - 8, cy + 4, label, { "text-anchor": "end", fill: C.ink }));
    svg.append(bar);
    svg.append(text(left + w + 6, cy + 4, fmtNumber(value), { fill: C.ink, class: "tabular-nums" }));
    const enter = () => {
      bar.style.setProperty("fill", C.dataHover);
      showTip(tip, svg, left + w, top, fmtNumber(value), `${cat} · ${spec.y.label}`);
    };
    const leave = () => {
      bar.style.setProperty("fill", C.data);
      tip.hidden = true;
    };
    const hit = s("rect", { x: left, y: cy - band / 2, width: W - left - MARGIN.right, height: band, fill: "transparent" });
    hit.addEventListener("pointerenter", enter);
    hit.addEventListener("pointerleave", leave);
    bar.addEventListener("focus", enter);
    bar.addEventListener("blur", leave);
    svg.append(hit);
  });
  const table = [[spec.x.label, spec.y.label], ...cats.map((c, i) => [c, fmtNumber(vals[i])])];
  return { svg, tip, legend: [], table };
}

function histogram(spec) {
  const height = 300;
  const { svg, tip } = frame(spec, height);
  const bins = spec.bins || [];
  const counts = bins.map((b) => b[2]);
  const yt = niceTicks(0, Math.max(...counts, 1), 5);
  const x = linear(bins[0][0], bins[bins.length - 1][1], MARGIN.left, W - MARGIN.right);
  const y = linear(0, yt[yt.length - 1], height - MARGIN.bottom, MARGIN.top);
  yAxis(svg, yt, y, MARGIN.left, W - MARGIN.right, spec.y.label);
  const base = y(0);
  bins.forEach(([lo, hi, count]) => {
    const x0 = x(lo) + 1;
    const x1 = x(hi) - 1;
    const w = Math.max(1, x1 - x0);
    const top = y(count);
    const r = Math.min(4, w / 2, (base - top) / 2);
    const d = count > 0
      ? `M${x0},${base} V${top + r} Q${x0},${top} ${x0 + r},${top} H${x1 - r} Q${x1},${top} ${x1},${top + r} V${base} Z`
      : "";
    if (!d) return;
    const col = s("path", { d, fill: C.data, tabindex: "0", role: "img", "aria-label": `${fmtNumber(lo)} to ${fmtNumber(hi)}: ${count}` });
    const enter = () => {
      col.style.setProperty("fill", C.dataHover);
      showTip(tip, svg, (x0 + x1) / 2, top, `${count}`, `${fmtNumber(lo)} – ${fmtNumber(hi)}`);
    };
    const leave = () => {
      col.style.setProperty("fill", C.data);
      tip.hidden = true;
    };
    const hit = s("rect", { x: x(lo), y: MARGIN.top, width: Math.max(1, x(hi) - x(lo)), height: base - MARGIN.top, fill: "transparent" });
    hit.addEventListener("pointerenter", enter);
    hit.addEventListener("pointerleave", leave);
    col.addEventListener("focus", enter);
    col.addEventListener("blur", leave);
    svg.append(col, hit);
  });
  svg.append(s("line", { x1: MARGIN.left, x2: W - MARGIN.right, y1: base, y2: base, stroke: C.axis }));
  const edges = niceTicks(bins[0][0], bins[bins.length - 1][1], 6).filter((t) => t >= bins[0][0] && t <= bins[bins.length - 1][1]);
  for (const t of edges) svg.append(text(x(t), height - MARGIN.bottom + 16, fmtNumber(t), { "text-anchor": "middle", class: "tabular-nums" }));
  xTitle(svg, height, spec.x.label);
  const table = [["from", "to", "count"], ...bins.map((b) => [fmtNumber(b[0]), fmtNumber(b[1]), String(b[2])])];
  return { svg, tip, legend: [], table };
}

const RENDERERS = { scatter, line, bar: bars, histogram };

function legendRow(items) {
  if (items.length < 2) return null;
  return h("div", { class: "flex flex-wrap gap-4 text-[11px] text-dim" }, items.map((item) => {
    const key = s("svg", { width: 18, height: 10, "aria-hidden": "true" },
      item.mark === "line" ? s("line", { x1: 1, x2: 17, y1: 5, y2: 5, stroke: item.color, "stroke-width": 2, "stroke-linecap": "round" }) : s("circle", { cx: 9, cy: 5, r: 4, fill: item.color }));
    return h("span", { class: "flex items-center gap-1.5" }, key, item.label);
  }));
}

function tableView(rows) {
  const [head, ...body] = rows;
  return h("div", { class: "max-h-64 overflow-auto" }, h("table", { class: "nyx-table" },
    h("thead", {}, h("tr", {}, head.map((cell) => h("th", {}, cell)))),
    h("tbody", {}, body.map((row) => h("tr", {}, row.map((cell) => h("td", { class: "tabular-nums" }, cell)))))));
}

export function renderChart(spec) {
  const renderer = RENDERERS[spec.type];
  const figure = h("figure", { class: "nyx-chart" });
  figure.append(h("figcaption", { class: "mb-2" }, h("div", { class: "text-[13px] font-bold text-fg" }, spec.title), spec.subtitle ? h("div", { class: "text-[11px] text-dim" }, spec.subtitle) : null));
  if (!renderer) {
    figure.append(h("p", { class: "text-mute" }, `unsupported chart type ${spec.type}`));
    return figure;
  }
  let built;
  try {
    built = renderer(spec);
  } catch (err) {
    figure.append(h("p", { class: "text-mute" }, "not enough data to draw this chart"));
    return figure;
  }
  const plot = h("div", { class: "relative" }, built.svg, built.tip);
  const table = tableView(built.table);
  table.hidden = true;
  const toggle = h("button", { class: "nyx-btn nyx-btn-ghost nyx-btn-sm", type: "button", "aria-pressed": "false" }, "table view");
  toggle.addEventListener("click", () => {
    const showTable = table.hidden;
    table.hidden = !showTable;
    plot.hidden = showTable;
    toggle.textContent = showTable ? "chart view" : "table view";
    toggle.setAttribute("aria-pressed", String(showTable));
  });
  figure.append(plot, table, h("div", { class: "mt-2 flex items-center justify-between gap-2" }, legendRow(built.legend) || h("span"), toggle));
  return figure;
}
