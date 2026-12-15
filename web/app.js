/* FUNBOX 表情备注助手 前端逻辑（pywebview）。 */
/* 供外部探针读取的引用（测试用）。 */
Object.defineProperty(window, "state", {
  get: () => (typeof state !== "undefined" ? state : undefined),
  configurable: true,
});
"use strict";

let api = null;
let readyResolve = null;
const readyPromise = new Promise((resolve) => (readyResolve = resolve));

window.addEventListener("pywebviewready", () => {
  api = window.pywebview.api;
  readyResolve();
});

const state = {
  settings: null,
  items: [],            // {md5, packs, packs_list, current_title, has_file, mtime}
  itemMap: new Map(),   // md5 -> item（几千张时避免每次线性查找）
  view: [],             // 过滤 + 排序后的可见列表（分页基于它）
  viewDirty: true,      // 排序键或数据变了才重建视图
  thumbs: {},           // md5 -> dataURL（按页按需加载）
  results: {},          // md5 -> {title, text, summarize, expression, raw, animated, frames}
  errors: {},           // md5 -> message
  newTitles: {},        // md5 -> title
  status: {},           // md5 -> '' | 'running' | 'done' | 'fail' | 'skip'
  selected: new Set(),
  current: null,        // md5 of detail
  analysisRunning: false,
  batchTotal: 0,
  batchDone: 0,
  page: 1,
  pageSize: 200,
  root: "",             // 当前扫描的 Sticker 目录（所属包筛选按目录记忆）
  sortKey: "mtime",     // 默认按修改时间
  sortDir: -1,          // -1 从新到旧
  packFilter: null,     // null = 全部；否则是选中的包名 Set
  editModelId: null,    // null=新增
};

/* ---------------- utils ---------------- */
const $ = (id) => document.getElementById(id);

function toast(msg, isErr = false) {
  const el = $("toast");
  el.textContent = msg;
  el.className = "toast show" + (isErr ? " err" : "");
  clearTimeout(el._t);
  el._t = setTimeout(() => (el.className = "toast" + (isErr ? " err" : "")), 2600);
}

function confirmBox(title, msg) {
  return new Promise((resolve) => {
    $("modal-title").textContent = title;
    $("modal-msg").textContent = msg;
    $("modal-mask").classList.add("show");
    const done = (val) => {
      $("modal-mask").classList.remove("show");
      $("modal-ok").onclick = $("modal-cancel").onclick = null;
      resolve(val);
    };
    $("modal-ok").onclick = () => done(true);
    $("modal-cancel").onclick = () => done(false);
  });
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

/* ---------------- tabs ---------------- */
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b === btn));
    document.querySelectorAll(".page").forEach((p) =>
      p.classList.toggle("active", p.id === "page-" + btn.dataset.page));
    if (btn.dataset.page === "settings") loadSettingsPage();
  });
});

/* ---------------- render table ---------------- */
function statusInfo(md5) {
  if (state.status[md5] === "running") return { text: "解析中", cls: "status-run" };
  if (state.status[md5] === "fail") return { text: "失败", cls: "status-err" };
  if (state.status[md5] === "skip") return { text: "已跳过", cls: "muted" };
  if (state.results[md5]) return { text: "完成", cls: "status-ok" };
  if (!md5HasFile(md5)) return { text: "缺图片", cls: "status-err" };
  return { text: "待解析", cls: "status-pend" };
}

function md5HasFile(md5) {
  const item = state.itemMap.get(md5);
  return item ? item.has_file : false;
}

/* 排序 / 过滤：视图列表由 state.items 派生，分页基于视图。
   视图只在排序、筛选或数据变化时重建，避免每次重绘都排 9000 行。 */
function itemSortValue(item, key) {
  switch (key) {
    case "mtime": return item.mtime || 0;
    case "size": return item.size || 0;
    case "file": return item.md5;
    case "title": return item.current_title ? 1 : 0;
    case "newtitle": {
      const t = state.newTitles[item.md5] || (state.results[item.md5] ? state.results[item.md5].title : "");
      return t ? 1 : 0;
    }
    case "status": {
      // 已解析（完成）→ 失败/跳过/解析中 → 待解析 → 缺图片
      const s = state.status[item.md5];
      if (s === "done" || state.results[item.md5]) return 0;
      if (s === "fail" || s === "skip" || s === "running") return 1;
      return item.has_file ? 2 : 3;
    }
    default: return 0;
  }
}

function markViewDirty() {
  state.viewDirty = true;
}

function rebuildView() {
  let list = state.items;
  if (state.packFilter) {
    list = list.filter((i) => (i.packs_list || []).some((p) => state.packFilter.has(p)));
  } else {
    list = list.slice();
  }
  const key = state.sortKey;
  const dir = state.sortDir;
  const isText = key === "file";
  // 先算一次排序值，避免比较函数里反复查表
  const decorated = list.map((item) => ({ item, v: itemSortValue(item, key) }));
  decorated.sort((a, b) => {
    let cmp;
    if (isText) cmp = a.v < b.v ? -1 : a.v > b.v ? 1 : 0;
    else cmp = a.v - b.v;
    if (cmp === 0) cmp = a.item.md5 < b.item.md5 ? -1 : a.item.md5 > b.item.md5 ? 1 : 0;
    return cmp * dir;
  });
  state.view = decorated.map((d) => d.item);
  state.viewDirty = false;
}

/* 分页：几千张时不能一次铺满 DOM，每页最多 500 行 */
function pageCount() {
  return Math.max(1, Math.ceil(state.view.length / state.pageSize));
}

function pageSlice() {
  const start = (state.page - 1) * state.pageSize;
  return state.view.slice(start, start + state.pageSize);
}

function clampPage() {
  state.page = Math.min(Math.max(1, state.page), pageCount());
}

function fmtTime(ts) {
  if (!ts) return "—";
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function fmtSize(bytes) {
  if (!bytes) return "—";
  if (bytes < 1024) return bytes + " B";
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KB";
  return (bytes / 1024 / 1024).toFixed(2) + " MB";
}

function ensureView() {
  if (state.viewDirty) rebuildView();
}

function renderTable() {
  ensureView();
  clampPage();
  const rows = $("rows");
  const visible = pageSlice();
  rows.innerHTML = visible.map((item) => {
    const st = statusInfo(item.md5);
    const thumb = state.thumbs[item.md5]
      ? `<img src="${state.thumbs[item.md5]}" alt="">`
      : `<div style="width:44px;height:44px;border-radius:6px;background:var(--panel2)"></div>`;
    const sel = state.selected.has(item.md5) ? " selected" : "";
    return `<tr data-md5="${item.md5}" class="${sel}">
      <td class="thumb">${thumb}</td>
      <td class="muted" title="${esc(item.md5)}">${esc(item.md5)}</td>
      <td class="muted">${fmtSize(item.size)}</td>
      <td class="muted">${fmtTime(item.mtime)}</td>
      <td>${esc(item.packs)}</td>
      <td class="muted">${item.current_title ? esc(item.current_title) : "—"}</td>
      <td>${esc(state.newTitles[item.md5] || (state.results[item.md5] ? state.results[item.md5].title : ""))}</td>
      <td class="${st.cls}">${st.text}</td>
      <td class="filler"></td>
    </tr>`;
  }).join("");
  renderSortIndicators();
  renderPager();
  updateStats();
  updateProgress();
  loadVisibleThumbs();
}

/* 顶部统计：总数 / 已备注（已写入 Config）/ 已完成（总数 - 待解析 - 解析中） */
function updateStats() {
  const total = state.items.length;
  let noted = 0;
  let pending = 0;
  let running = 0;
  for (const item of state.items) {
    if (item.current_title) noted++;
    const s = state.status[item.md5];
    if (s === "running") { running++; continue; }
    if (item.has_file && !state.results[item.md5] && !s) pending++;
  }
  const fmt = (n) => (total ? n.toLocaleString() : "—");
  $("st-total").textContent = fmt(total);
  $("st-noted").textContent = fmt(noted);
  $("st-done").textContent = fmt(total - pending - running);
}

function renderSortIndicators() {
  document.querySelectorAll("#list-table thead th.sortable").forEach((th) => {
    const ind = th.querySelector(".ind");
    if (!ind) return;
    ind.textContent = th.dataset.sort === state.sortKey ? (state.sortDir < 0 ? "▼" : "▲") : "";
  });
}

function renderPager() {
  const total = pageCount();
  $("p-info").textContent = state.view.length
    ? `第 ${state.page} / ${total} 页 · 共 ${state.view.length} 个` +
      (state.packFilter ? `（已筛选，全部 ${state.items.length} 个）` : "")
    : (state.items.length ? "当前筛选没有匹配的表情包" : "");
  $("p-prev").disabled = state.page <= 1;
  $("p-next").disabled = state.page >= total;
  $("p-jump").max = String(total);
  if (document.activeElement !== $("p-jump")) $("p-jump").value = String(state.page);
  $("p-selinfo").textContent = state.selected.size ? `已选 ${state.selected.size} 个` : "";
}

/* 缩略图只取当前页缺的那些 */
const thumbPending = new Set();
async function loadVisibleThumbs() {
  if (!api) return;
  const missing = pageSlice()
    .map((i) => i.md5)
    .filter((m) => !(m in state.thumbs) && !thumbPending.has(m));
  if (!missing.length) return;
  missing.forEach((m) => thumbPending.add(m));
  try {
    const r = await api.thumbs_for(missing);
    if (r && r.ok) {
      Object.assign(state.thumbs, r.thumbs || {});
      scheduleRender();
    }
  } catch (e) {
    /* 忽略 */
  } finally {
    missing.forEach((m) => thumbPending.delete(m));
  }
}

/* 合并重绘：解析时每张图会触发多次状态变化，按帧节流成一次 */
let renderQueued = false;
function scheduleRender() {
  // 按状态/新备注排序时，结果变化会改变顺序，需要重建视图
  if (state.sortKey === "status" || state.sortKey === "newtitle") markViewDirty();
  if (renderQueued) return;
  renderQueued = true;
  requestAnimationFrame(() => {
    renderQueued = false;
    renderTable();
  });
}

$("rows").addEventListener("click", (ev) => {
  const tr = ev.target.closest("tr[data-md5]");
  if (!tr) return;
  const md5 = tr.dataset.md5;
  if (ev.ctrlKey || ev.metaKey) {
    if (state.selected.has(md5)) state.selected.delete(md5);
    else state.selected.add(md5);
  } else if (ev.shiftKey && state.current) {
    const ids = state.view.map((i) => i.md5);
    const a = ids.indexOf(state.current), b = ids.indexOf(md5);
    if (a >= 0 && b >= 0) {
      ids.slice(Math.min(a, b), Math.max(a, b) + 1).forEach((m) => state.selected.add(m));
    }
  } else {
    state.selected.clear();
    state.selected.add(md5);
  }
  state.current = md5;
  renderTable();
  showDetail(md5);
});

$("p-prev").addEventListener("click", () => { state.page--; renderTable(); });
$("p-next").addEventListener("click", () => { state.page++; renderTable(); });
$("p-size").addEventListener("change", () => {
  state.pageSize = parseInt($("p-size").value, 10) || 200;
  state.page = 1;
  renderTable();
});
$("p-jump").addEventListener("change", () => {
  state.page = parseInt($("p-jump").value, 10) || 1;
  renderTable();
});

/* ---------------- 表头排序 / 拖动列宽 / 所属包筛选 ---------------- */
const COL_MIN = 52;

/* 拖动列宽：按 colgroup 的 col 宽度算。
   WebView2 的 localStorage 不跨重启，列宽只能存后端设置。 */
const tableCols = [...$("list-table").querySelectorAll("colgroup col")];

function applyColWidths(widths) {
  if (!widths) return;
  tableCols.forEach((col) => {
    const w = parseInt(widths[col.dataset.col], 10);
    if (w > 0) col.style.width = w + "px";
  });
}

(function initColumnResize() {
  const table = $("list-table");
  const cols = tableCols;

  table.querySelectorAll("thead th .rz").forEach((handle, idx) => {
    handle.addEventListener("mousedown", (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      const col = cols[idx];
      if (!col) return;
      const startX = ev.clientX;
      const startW = col.getBoundingClientRect().width;
      handle.classList.add("dragging");
      document.body.style.cursor = "col-resize";
      const move = (e) => {
        const w = Math.max(COL_MIN, Math.round(startW + e.clientX - startX));
        col.style.width = w + "px";
      };
      const up = () => {
        handle.classList.remove("dragging");
        document.body.style.cursor = "";
        document.removeEventListener("mousemove", move);
        document.removeEventListener("mouseup", up);
        const widths = {};
        cols.forEach((c) => {
          if (c.dataset.col) widths[c.dataset.col] = Math.round(c.getBoundingClientRect().width);
        });
        if (state.settings) state.settings.col_widths = widths;
        if (api) api.save_col_widths(widths).catch(() => {});
      };
      document.addEventListener("mousemove", move);
      document.addEventListener("mouseup", up);
    });
  });
})();

/* 表头点击排序：同一列再点切换方向，换列时用各列的自然默认方向
   有内容的（有备注 / 已解析）默认排在前面，和「状态」一致 */
const SORT_DEFAULT_DIR = { mtime: -1, size: -1, file: 1, title: -1, newtitle: -1, status: 1 };
$("list-table").querySelectorAll("thead th.sortable").forEach((th) => {
  th.addEventListener("click", (ev) => {
    if (ev.target.classList.contains("rz")) return;
    const key = th.dataset.sort;
    if (state.sortKey === key) state.sortDir = -state.sortDir;
    else { state.sortKey = key; state.sortDir = SORT_DEFAULT_DIR[key] || 1; }
    state.page = 1;
    rebuildView();
    renderTable();
  });
});

/* 所属包：扫描后默认全选；点表头展开包列表多选 */
function packNames() {
  const seen = [];
  for (const item of state.items) {
    for (const p of item.packs_list || []) if (!seen.includes(p)) seen.push(p);
  }
  return seen.sort((a, b) => a.localeCompare(b, "zh-CN"));
}

function renderPacksMenu() {
  const names = packNames();
  const list = $("packs-list");
  if (!names.length) {
    list.innerHTML = `<div class="hint" style="padding:8px 12px">还没有扫描到所属包</div>`;
    $("packs-count").textContent = "";
    $("packs-all").checked = false;
    $("packs-all").disabled = true;
    return;
  }
  $("packs-all").disabled = false;
  list.innerHTML = names.map((name) => {
    const on = !state.packFilter || state.packFilter.has(name);
    return `<label><input type="checkbox" data-pack="${esc(name)}"${on ? " checked" : ""}>` +
           `<span title="${esc(name)}">${esc(name)}</span></label>`;
  }).join("");
  updatePacksCount();
}

function updatePacksCount() {
  const names = packNames();
  const on = state.packFilter ? names.filter((n) => state.packFilter.has(n)).length : names.length;
  $("packs-count").textContent = `已选 ${on} / ${names.length}`;
  $("packs-all").checked = on === names.length && names.length > 0;
  $("packs-all").indeterminate = on > 0 && on < names.length;
  updatePacksHint();
}

/* 表头上直接标出「筛了几个包」，突出显示当前状态 */
function updatePacksHint() {
  const names = packNames();
  $("packs-hint").textContent = state.packFilter ? ` ${state.packFilter.size}/${names.length}` : "";
}

function applyPackFilter() {
  // 全选等于不过滤
  const names = packNames();
  if (state.packFilter && names.every((n) => state.packFilter.has(n))) state.packFilter = null;
  state.page = 1;
  updatePacksHint();
  savePackFilter();
  rebuildView();
  renderTable();
}

$("list-table").querySelector('thead th[data-menu="packs"]').addEventListener("click", (ev) => {
  if (ev.target.classList.contains("rz")) return;
  const menu = $("packs-menu");
  const show = !menu.classList.contains("show");
  if (show) {
    renderPacksMenu();
    positionPacksMenu();
  }
  menu.classList.toggle("show", show);
});

/* 下拉贴着「所属包」表头展开，超出右边界时往回收 */
function positionPacksMenu() {
  const menu = $("packs-menu");
  const th = $("list-table").querySelector('thead th[data-menu="packs"]');
  const pane = menu.parentElement;
  if (!th || !pane) return;
  const t = th.getBoundingClientRect();
  const p = pane.getBoundingClientRect();
  const width = menu.offsetWidth || 300;
  let left = t.left - p.left;
  left = Math.max(4, Math.min(left, p.width - width - 4));
  menu.style.left = left + "px";
  menu.style.right = "auto";
  menu.style.top = (t.bottom - p.top) + "px";
}

$("packs-list").addEventListener("change", (ev) => {
  const box = ev.target.closest("input[data-pack]");
  if (!box) return;
  const name = box.dataset.pack;
  if (!state.packFilter) state.packFilter = new Set(packNames());
  if (box.checked) state.packFilter.add(name);
  else state.packFilter.delete(name);
  updatePacksCount();
  applyPackFilter();
});

$("packs-all").addEventListener("change", () => {
  state.packFilter = $("packs-all").checked ? null : new Set();
  renderPacksMenu();
  applyPackFilter();
});

/* 所属包筛选按 Sticker 目录分别记住（存后端设置），下次打开同一目录时恢复 */
function restorePackFilter(saved) {
  state.packFilter = null;
  if (!Array.isArray(saved) || !saved.length) return;
  const names = packNames();
  const set = new Set(saved.filter((n) => names.includes(n)));
  if (!set.size) return;                       // 记录里的包都没了，当作全选
  state.packFilter = set.size === names.length ? null : set;
}

function savePackFilter() {
  if (!api || !state.root) return;
  const names = state.packFilter ? [...state.packFilter] : [];
  api.save_pack_filter(names).catch(() => {});
}

/* 点击别处收起包列表 */
document.addEventListener("mousedown", (ev) => {
  const menu = $("packs-menu");
  if (!menu.classList.contains("show")) return;
  if (menu.contains(ev.target)) return;
  if (ev.target.closest('th[data-menu="packs"]')) return;
  menu.classList.remove("show");
});

/* ---------------- detail ---------------- */
async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch (e) {
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand("copy");
      document.body.removeChild(ta);
      return ok;
    } catch (e2) {
      return false;
    }
  }
}

$("d-meta").addEventListener("click", async (ev) => {
  const btn = ev.target.closest("[data-copy]");
  if (!btn) return;
  const ok = await copyText(btn.dataset.copy || "");
  toast(ok ? "路径已复制" : "复制失败，可以手动选中路径复制", !ok);
});

async function showDetail(md5) {
  const item = state.itemMap.get(md5);
  if (!item) return;
  $("d-status").textContent = statusInfo(md5).text;
  $("d-title").value = state.newTitles[md5] || (state.results[md5] ? state.results[md5].title : "");
  const res = state.results[md5];
  const err = state.errors[md5];
  $("d-result").textContent = res
    ? (res.text ? `文字：${res.text}\n` : "") +
      (res.summarize ? `概括：${res.summarize}\n` : "") +
      `表达：${res.expression}\n备注：${res.title}\n\n原始返回：\n${res.raw}`
    : (err ? "解析失败：" + err : "尚未解析。选择模型后点击「解析选中」或「解析全部」。");

  $("d-preview").innerHTML = "加载中…";
  $("d-meta").innerHTML = "";
  try {
    const p = await api.preview(md5);
    if (p.ok) {
      // 动图后端给的是原图 data URL，浏览器会自己播放；静态图是压缩后的预览
      $("d-preview").innerHTML = p.image ? `<img src="${esc(p.image)}" alt="">` : "无图片";
      const dim = p.width ? `${p.width}×${p.height}` : "";
      const frames = p.frames > 1 ? ` · ${p.frames} 帧` : "";
      $("d-meta").innerHTML =
        `<b>${esc(p.path ? p.path.split(/[\\/]/).pop() : item.md5)}</b><br>` +
        `所属包：${esc(item.packs)}${p.format ? " · " + esc(p.format) : ""}${frames}` +
        (dim ? ` · ${dim}` : "") + ` · <span class="nowrap">${fmtSize(item.size)}</span>` +
        (p.path
          ? `<div class="path-row"><span class="path" title="${esc(p.path)}">${esc(p.path)}</span>` +
            `<a class="link" data-copy="${esc(p.path)}">复制路径</a></div>`
          : "");
    } else {
      $("d-preview").textContent = p.error || "无法加载预览";
    }
  } catch (e) {
    $("d-preview").textContent = "无法加载预览";
  }
}

$("d-title").addEventListener("input", () => {
  if (!state.current) return;
  const v = $("d-title").value.trim();
  if (v) state.newTitles[state.current] = v;
  else delete state.newTitles[state.current];
  if (state.sortKey === "newtitle") markViewDirty();
  renderTable();
});

$("d-open").addEventListener("click", async () => {
  if (!state.current) return;
  const r = await api.open_image(state.current);
  if (!r.ok) toast(r.error, true);
});

$("d-reanalyze").addEventListener("click", async () => {
  if (!state.current || state.analysisRunning) return;
  await startAnalysis([state.current], true);  // 手动重解析：强制，不受「跳过已有备注」限制
});

/* 清除结果：选中多个时清这多个，只有一个就清当前这张 */
$("d-clear").addEventListener("click", async () => {
  const ids = state.selected.size > 1
    ? [...state.selected]
    : (state.current ? [state.current] : []);
  if (!ids.length) return;
  for (const md5 of ids) {
    delete state.results[md5];
    delete state.errors[md5];
    delete state.newTitles[md5];
    delete state.status[md5];
  }
  if (ids.length > 1) await api.clear_cached_many(ids);
  else await api.clear_cached(ids[0]);
  markViewDirty();
  renderTable();
  if (state.current) showDetail(state.current);
  toast(`已清除 ${ids.length} 个解析结果`);
});

/* ---------------- scan ---------------- */
$("browse").addEventListener("click", async () => {
  const r = await api.choose_folder();
  if (r.cancelled) return;
  if (!r.ok) { toast(r.error || "请选择 Sticker 文件夹", true); return; }
  $("path").value = r.path;
  if (r.hint) toast(r.hint);
  doScan();
});

$("scan").addEventListener("click", () => doScan());
$("path").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") doScan();
});

async function doScan() {
  const root = $("path").value.trim();
  if (!root) { toast("请先选择 Sticker 文件夹", true); return; }
  $("scan").disabled = true;
  $("scan").textContent = "扫描中…";
  try {
    const r = await api.scan(root);
    if (!r.ok) {
      toast(r.error, true);
      $("p-summary").textContent = r.error || "扫描失败";
      return;
    }
    // 后端可能自动纠正到 Sticker 这一层，回填真实路径
    if (r.root && r.root !== root) $("path").value = r.root;
    if (r.hint) toast(r.hint);
    state.items = r.items;
    state.itemMap = new Map(r.items.map((i) => [i.md5, i]));
    state.thumbs = {};
    state.page = 1;
    state.selected.clear();
    state.current = null;
    state.root = r.root || root;
    restorePackFilter(r.pack_filter);   // 这个目录上次选过哪些包就恢复成哪些，没记录则全选
    updatePacksHint();
    markViewDirty();
    state.results = {}; state.errors = {}; state.newTitles = {}; state.status = {};
    // 恢复上次解析过的结果（暂存，重启后仍在）
    const cached = r.cached || {};
    for (const [md5, data] of Object.entries(cached)) {
      state.results[md5] = data;
      state.newTitles[md5] = data.title || "";
      state.status[md5] = "done";
    }
    renderTable();
    $("d-preview").innerHTML = "选择左侧表情包";
    $("d-meta").innerHTML = "";
    $("d-result").textContent = "尚未解析。";
    const cachedCount = Object.keys(cached).length;
    let summary = `扫描完成：${r.items.length} 个表情包`;
    if (cachedCount) summary += `（已恢复 ${cachedCount} 条解析结果）`;
    if (r.warnings && r.warnings.length) summary += "，" + r.warnings.join(" ");
    $("p-summary").textContent = summary;
    toast(`扫描完成：${r.items.length} 个表情包`);
  } finally {
    $("scan").disabled = false;
    $("scan").textContent = "扫描";
  }
}

/* ---------------- analysis ---------------- */
$("analyze-sel").addEventListener("click", async () => {
  if (state.analysisRunning) return;
  if (!state.selected.size) { toast("请先在列表中选择表情包", true); return; }
  await startAnalysis([...state.selected]);
});

/* 一键选中「当前视图下没备注、也没解析结果」的图片 */
$("select-unparsed").addEventListener("click", () => {
  ensureView();
  const targets = state.view.filter(
    (i) => i.has_file && !i.current_title && !state.results[i.md5]);
  if (!targets.length) { toast("当前视图下没有「未解析且无备注」的图片", true); return; }
  state.selected = new Set(targets.map((i) => i.md5));
  renderTable();
  toast(`已选中 ${targets.length} 个未解析项`);
});

/* Ctrl+A 选中当前视图下全部图片 */
document.addEventListener("keydown", (ev) => {
  if (!(ev.ctrlKey || ev.metaKey) || String(ev.key).toLowerCase() !== "a") return;
  const el = ev.target;
  if (el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA" ||
             el.tagName === "SELECT" || el.isContentEditable)) return;
  ev.preventDefault();
  ensureView();
  if (!state.view.length) return;
  state.selected = new Set(state.view.map((i) => i.md5));
  renderTable();
  toast(`已选中当前视图全部 ${state.selected.size} 个`);
});

$("analyze-all").addEventListener("click", async () => {
  if (state.analysisRunning) return;
  if (!state.items.length) { toast("请先扫描 Sticker 文件夹", true); return; }
  ensureView();
  const skipExisting = !!(state.settings && state.settings.skip_existing);
  // 「解析全部」作用于当前所属包筛选后的列表
  const scope = state.view;
  const targets = scope.filter((i) => i.has_file && !(skipExisting && i.current_title));
  const n = targets.length;
  if (!n) {
    toast(skipExisting ? "所有表情包都已有备注，已按设置跳过" : "没有可解析的图片文件", true);
    return;
  }
  if (n > 10) {
    const extra = skipExisting ? `（已按设置排除 ${scope.filter((i) => i.has_file && i.current_title).length} 个已有备注的）` : "";
    const scopeText = state.packFilter ? `（当前筛选的 ${scope.length} 个里）` : "";
    const go = await confirmBox("开始解析", `将调用模型解析 ${n} 个表情包${scopeText}${extra}，可能产生费用。是否继续？`);
    if (!go) return;
  }
  await startAnalysis(targets.map((i) => i.md5));
});

$("stop").addEventListener("click", async () => {
  await api.stop_analysis();
  toast("正在停止…当前请求会自然结束");
});

window.__trayAnalyzeAll = async () => {
  if (state.analysisRunning || !state.items.length) return;
  await startAnalysis(state.items.map((i) => i.md5));
};

async function startAnalysis(md5List, force = false) {
  const r = await api.analyze(md5List, force);
  if (!r.ok) { toast(r.error, true); return; }
  const skipped = r.skipped || [];
  state.analysisRunning = true;
  state.batchTotal = r.total;
  state.batchDone = 0;
  md5List.forEach((m) => {
    if (!md5HasFile(m)) return;
    if (skipped.includes(m)) state.status[m] = "skip";
    else state.status[m] = "running";
  });
  if (skipped.length) toast(`按设置跳过 ${skipped.length} 个已有备注的表情包`);
  $("stop").disabled = false;
  setButtonsDisabled(true);
  updateRunInfo(null);
  showRunbar(true);
  renderTable();
}

function setButtonsDisabled(dis) {
  ["analyze-sel", "analyze-all", "apply", "scan", "browse", "select-unparsed"]
    .forEach((id) => ($(id).disabled = dis));
  $("path").disabled = dis;
}

function updateProgress() {
  const pct = state.batchTotal ? (state.batchDone / state.batchTotal) * 100 : 0;
  $("p-fill").style.width = pct + "%";
  $("p-text").textContent = state.batchTotal ? `${state.batchDone} / ${state.batchTotal}` : "";
  $("run-fill").style.width = pct + "%";
  $("run-count").textContent = state.batchTotal
    ? `${state.batchDone} / ${state.batchTotal}` : "";
}

/* 顶部「正在解析哪个包、哪张图」的状态条 */
function showRunbar(show) {
  $("runbar").classList.toggle("show", !!show);
}

function updateRunInfo(md5) {
  const item = md5 ? state.itemMap.get(md5) : null;
  $("run-pack").textContent = item ? (item.packs_list || []).join("、") : "";
  $("run-file").textContent = md5 ? md5.slice(0, 12) + "…" : "";
}

/* 关窗前确认：只在解析中且没开「关闭到托盘」时由后端调用 */
window.__confirmClose = async () => {
  const left = Math.max(0, state.batchTotal - state.batchDone);
  const go = await confirmBox(
    "正在解析",
    `还有 ${left} 张没解析完，关闭窗口会中断当前任务（已完成的结果会保留）。确定关闭吗？`);
  if (go) {
    try { await api.quit_app(); } catch (e) { /* 忽略 */ }
  }
};

function finishBatch(cancelled, counts = null) {
  state.analysisRunning = false;
  state.batchTotal = 0;
  $("stop").disabled = true;
  showRunbar(false);
  setButtonsDisabled(false);
  // 正常路径按本地状态统计；事件被丢弃时改用后端计数
  const ok = counts && typeof counts.ok === "number"
    ? counts.ok : Object.values(state.status).filter((s) => s === "done").length;
  const fail = counts && typeof counts.fail === "number"
    ? counts.fail : Object.values(state.status).filter((s) => s === "fail").length;
  const skipLocal = Object.values(state.status).filter((s) => s === "skip").length;
  // 事件被丢弃时本地状态不全，用后端「按设置跳过」的计数兜底
  const skip = counts && typeof counts.skipped_existing === "number"
    ? Math.max(skipLocal, counts.skipped_existing) : skipLocal;
  $("p-summary").textContent =
    (cancelled ? "已停止：" : "解析完成：") +
    `成功 ${ok}，失败 ${fail}` + (skip ? `，跳过 ${skip}` : "");
  renderTable();
  if (state.current) showDetail(state.current);
}

/* 事件处理：后端把进度写进队列，前端轮询取走。
   不能由后端 evaluate_js 推送——窗口收进托盘后 WebView2 挂起脚本执行，
   推送会把解析线程全部卡死。 */
function handleEvent(data) {
  if (!data || typeof data.event !== "string") return;
  const md5 = data.md5;
  switch (data.event) {
    case "analyze_start":
      if (md5) {
        state.status[md5] = "running";
        updateRunInfo(md5);
        scheduleRender();
        if (state.current === md5) showDetail(md5);
      }
      break;
    case "analyze_ok":
      if (md5) {
        state.results[md5] = {
          title: data.title, text: data.text, summarize: data.summarize,
          expression: data.expression,
          raw: data.raw, animated: data.animated, frames: data.frames,
        };
        state.newTitles[md5] = data.title;
        state.status[md5] = "done";
        state.batchDone++;
        scheduleRender();
        if (state.current === md5) showDetail(md5);
      }
      break;
    case "analyze_fail":
      if (md5) {
        state.errors[md5] = data.error || "未知错误";
        state.status[md5] = "fail";
        state.batchDone++;
        scheduleRender();
        if (state.current === md5) showDetail(md5);
      }
      break;
    case "analyze_skip":
      if (md5) { state.status[md5] = "skip"; state.batchDone++; scheduleRender(); }
      break;
    case "batch_done":
      finishBatch(!!data.cancelled, { skipped_existing: data.skipped_existing });
      break;
  }
}

window.__pushEvent = handleEvent;

/* 事件溢出后整体刷新：用后端结果快照替换本地状态 */
function applySnapshot(snapshot) {
  for (const [md5, data] of Object.entries(snapshot || {})) {
    state.results[md5] = data;
    state.newTitles[md5] = data.title || "";
    state.status[md5] = "done";
  }
  scheduleRender();
  if (state.current) showDetail(state.current);
}

/* 轮询解析进度：只要窗口可见就每 400ms 拉一次，隐藏时停止（恢复后补拉）。 */
let pollTimer = null;

async function pollEvents() {
  if (!api) return;
  try {
    const r = await api.poll_events();
    if (r && r.ok) {
      // 事件队列溢出（窗口在托盘期间不轮询）：丢弃的进度用全量快照补回来
      const overflowed = !!(r.overflow && r.snapshot);
      if (overflowed) applySnapshot(r.snapshot);
      for (const ev of r.events) handleEvent(ev);
      // 托盘发起解析时前端不知道，用轮询结果补齐运行状态
      if (!state.analysisRunning && r.running) {
        state.analysisRunning = true;
        state.batchTotal = r.total || state.batchTotal;
        state.batchDone = r.done || 0;
        setButtonsDisabled(true);
        $("stop").disabled = false;
        showRunbar(true);
        renderTable();
      } else if (state.analysisRunning && r.running) {
        // 事件可能被丢弃，用后端计数校准进度
        if (typeof r.done === "number" && r.done > state.batchDone) {
          state.batchDone = r.done;
          updateProgress();
        }
      }
      if (state.analysisRunning && !r.running && !r.events.some((e) => e.event === "batch_done")) {
        if (typeof r.done === "number") state.batchDone = r.done;
        finishBatch(!!r.cancel, { ok: r.ok, fail: r.fail, skipped_existing: r.skipped_existing });
      }
    }
  } catch (e) {
    /* 窗口不可用时忽略，下次再拉 */
  }
}

function startPolling() {
  if (pollTimer) return;
  pollTimer = setInterval(pollEvents, 400);
  pollEvents();
}

function stopPolling() {
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) stopPolling();
  else startPolling();
});
window.addEventListener("focus", () => { startPolling(); pollEvents(); });

/* ---------------- apply ---------------- */
$("apply").addEventListener("click", async () => {
  if (state.analysisRunning) return;
  const titles = {};
  for (const [md5, t] of Object.entries(state.newTitles)) {
    if (t && t.trim()) titles[md5] = t.trim();
  }
  if (!Object.keys(titles).length) { toast("没有可写入的新备注", true); return; }
  const r = await api.apply_titles(titles);
  if (!r.ok) { toast(r.error, true); return; }
  // 已写入的从暂存里移除
  const applied = Object.keys(titles);
  for (const md5 of applied) {
    delete state.newTitles[md5];
    delete state.results[md5];
    delete state.status[md5];
  }
  await api.clear_cached_many(applied);
  // 重新扫描以刷新当前备注
  const sr = await api.rescan_current();
  if (sr.ok) {
    state.items = sr.items;
    state.itemMap = new Map(sr.items.map((i) => [i.md5, i]));
    state.thumbs = {};
    markViewDirty();
    renderTable();
    if (state.current) showDetail(state.current);
  }
  showDoneDialog(r);
});

/* 写入完成：告诉用户 Config 在哪、接下来怎么替换 */
function showDoneDialog(r) {
  $("done-summary").textContent = r.message;
  $("done-path").textContent = r.config_dir || "";
  $("done-note").textContent = r.backup_dir
    ? `只替换 Config 文件夹即可，Storage 里的图片不用动。原文件已备份到 ${r.backup_dir}`
    : "只替换 Config 文件夹即可，Storage 里的图片不用动。";
  $("done-mask").classList.add("show");
}

$("done-close").addEventListener("click", () => $("done-mask").classList.remove("show"));
$("done-mask").addEventListener("click", (ev) => {
  if (ev.target === $("done-mask")) $("done-mask").classList.remove("show");
});
$("done-open").addEventListener("click", async () => {
  const r = await api.open_config_dir();
  if (!r.ok) toast(r.error, true);
});

/* ---------------- settings page ---------------- */
/* 设置页左侧导航切换 */
document.querySelectorAll(".side .nav").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".side .nav").forEach((b) => b.classList.toggle("active", b === btn));
    document.querySelectorAll("#page-settings .panel").forEach((p) =>
      p.classList.toggle("active", p.id === "panel-" + btn.dataset.panel));
  });
});

async function loadSettingsPage() {
  const r = await api.get_settings();
  if (!r.ok) return;
  const s = r.settings;
  $("s-sep").value = s.separator;
  $("s-conc").value = s.concurrency;
  $("s-timeout").value = s.timeout;
  $("s-maxside").value = s.image_max_side;
  $("s-skip").checked = s.skip_existing;
  $("s-mintray").checked = s.minimize_to_tray;
  $("s-closetray").checked = s.close_to_tray;
  // 自定义过才显示自定义内容；没自定义就显示默认提示词，方便在此基础上改
  $("s-prompt").value = s.prompt || s.default_prompt || "";
  state.settings = s;
  syncPromptHint();
  renderModels(s);
  fillModelSelect(s);
  fillEditorFromList(s);
}

function renderModels(s) {
  const rows = $("m-rows");
  rows.innerHTML = s.models.map((m) => {
    const active = m.id === s.active_model_id ? " selected" : "";
    const extra = [m.reasoning ? `思考:${m.reasoning}` : "", m.context ? `ctx:${m.context}` : ""]
      .filter(Boolean)
      .join(" ");
    return `<tr data-id="${esc(m.id)}" class="${active}">
      <td>${esc(m.name)}</td><td class="muted">${esc(m.model)}</td>
      <td class="muted">${esc(m.base_url)}${extra ? ` · ${esc(extra)}` : ""}</td></tr>`;
  }).join("");
}

$("m-rows").addEventListener("click", (ev) => {
  const tr = ev.target.closest("tr[data-id]");
  if (!tr) return;
  document.querySelectorAll("#m-rows tr").forEach((r) => r.classList.toggle("selected", r === tr));
  const m = state.settings.models.find((x) => x.id === tr.dataset.id);
  if (!m) return;
  state.editModelId = m.id;
  $("m-name").value = m.name;
  $("m-url").value = m.base_url;
  $("m-key").value = m.api_key;
  $("m-model").value = m.model;
  $("m-reasoning").value = m.reasoning || "";
  $("m-context").value = m.context || 0;
  $("m-recommend-hint").textContent = "";
});

function fillEditorFromList(s) {
  const active = s.models.find((m) => m.id === s.active_model_id);
  state.editModelId = active ? active.id : null;
  $("m-name").value = active ? active.name : "";
  $("m-url").value = active ? active.base_url : "";
  $("m-key").value = active ? active.api_key : "";
  $("m-model").value = active ? active.model : "";
  $("m-reasoning").value = (active && active.reasoning) || "";
  $("m-context").value = (active && active.context) || 0;
}

function fillModelSelect(s) {
  const sel = $("model");
  sel.innerHTML = s.models
    .map((m) => `<option value="${esc(m.id)}"${m.id === s.active_model_id ? " selected" : ""}>${esc(m.name)}</option>`)
    .join("");
  if (!s.models.length) sel.innerHTML = `<option value="">未配置模型</option>`;
}

$("model").addEventListener("change", async () => {
  const r = await api.set_active_model($("model").value);
  if (r.ok) { state.settings = r.settings; renderModels(r.settings); fillEditorFromList(r.settings); }
});

async function saveGeneralSettings(okMsg) {
  const r = await api.save_preferences(
    $("s-sep").value || "+",
    parseInt($("s-conc").value, 10) || 3,
    parseInt($("s-timeout").value, 10) || 120,
    parseInt($("s-maxside").value, 10) || 1568,
    $("s-skip").checked,
    $("s-mintray").checked,
    $("s-closetray").checked,
    $("s-prompt").value,
  );
  if (r.ok) { state.settings = r.settings; syncPromptHint(); toast(okMsg); }
  else toast(r.error || "保存失败", true);
}

$("s-save").addEventListener("click", () => saveGeneralSettings("设置已保存"));
$("s-save-prompt").addEventListener("click", () => saveGeneralSettings("提示词已保存"));

/* 提示词：留空 = 用默认；填回与默认一致也按默认存 */
function syncPromptHint() {
  const def = (state.settings && state.settings.default_prompt) || "";
  const cur = $("s-prompt").value.trim();
  $("s-prompt-hint").textContent = !cur || cur === def.trim() ? "当前使用默认提示词" : "当前使用自定义提示词";
}

$("s-prompt").addEventListener("input", syncPromptHint);

$("s-prompt-reset").addEventListener("click", () => {
  const def = (state.settings && state.settings.default_prompt) || "";
  $("s-prompt").value = def;
  syncPromptHint();
  toast("已填回默认提示词，点「保存」生效");
});

$("s-opendir").addEventListener("click", async () => {
  const r = await api.open_config_dir();
  if (!r.ok) toast(r.error, true);
});

$("s-openbackup").addEventListener("click", async () => {
  const r = await api.open_backup_dir();
  if (!r.ok) toast(r.error, true);
});

$("about-repo").addEventListener("click", async () => {
  const r = await api.open_repo();
  if (!r.ok) toast(r.error, true);
});

$("about-maibot").addEventListener("click", async () => {
  const r = await api.open_maibot();
  if (!r.ok) toast(r.error, true);
});

$("about-license").addEventListener("click", async () => {
  const r = await api.open_license();
  if (!r.ok) toast(r.error, true);
});

/* models */
$("m-add").addEventListener("click", () => {
  state.editModelId = null;
  ["m-name", "m-url", "m-key", "m-model"].forEach((id) => ($(id).value = ""));
  $("m-reasoning").value = "";
  $("m-context").value = 0;
  $("m-recommend-hint").textContent = "";
  document.querySelectorAll("#m-rows tr").forEach((r) => r.classList.remove("selected"));
  $("m-name").focus();
});

/* 推荐设置：查询模型能力后给出一键配置 */
$("m-recommend").addEventListener("click", async () => {
  const url = $("m-url").value.trim();
  const model = $("m-model").value.trim();
  if (!url || !model) { toast("请先填写接口地址和模型 ID", true); return; }
  $("m-recommend").disabled = true;
  $("m-recommend").textContent = "查询中…";
  $("m-recommend-hint").textContent = "";
  try {
    const r = await api.model_capabilities(url, $("m-key").value, model);
    if (!r.ok) { toast(r.error || "查询失败", true); return; }
    const levels = r.levels || [];
    // 推荐逻辑：表情标注是简单识别任务，低档思考即可，兼顾速度与准确
    let pick = "";
    if (r.supports_reasoning && levels.length) {
      if (levels.includes("low")) pick = "low";
      else if (levels.includes("medium")) pick = "medium";
      else if (levels.includes("minimal")) pick = "minimal";
      else pick = levels[0];
    }
    const ctx = r.context ? Math.min(r.context, 32000) : 0;
    $("m-reasoning").value = pick;
    $("m-context").value = ctx;
    const levelText = pick ? `思考 ${pick}` : "不支持思考参数";
    const ctxText = r.context ? `上下文 ${r.context.toLocaleString()}（推荐用 ${ctx.toLocaleString()}）` : "未提供上下文信息";
    $("m-recommend-hint").textContent = `已推荐：${levelText}；${ctxText}`;
    toast("已填入推荐值，点「保存模型」生效");
  } finally {
    $("m-recommend").disabled = false;
    $("m-recommend").textContent = "推荐设置";
  }
});

$("m-del").addEventListener("click", async () => {
  if (!state.editModelId) { toast("请先选择要删除的模型", true); return; }
  const r = await api.delete_model(state.editModelId);
  if (r.ok) {
    state.settings = r.settings;
    renderModels(r.settings); fillModelSelect(r.settings); fillEditorFromList(r.settings);
    toast("已删除");
  } else toast(r.error, true);
});

$("m-show").addEventListener("change", () => {
  $("m-key").type = $("m-show").checked ? "text" : "password";
});

$("m-save").addEventListener("click", async () => {
  const r = await api.save_model(
    state.editModelId || "",
    $("m-name").value,
    $("m-url").value,
    $("m-key").value,
    $("m-model").value,
    $("m-reasoning").value,
    parseInt($("m-context").value, 10) || 0,
  );
  if (r.ok) {
    state.settings = r.settings;
    state.editModelId = r.id;
    renderModels(r.settings); fillModelSelect(r.settings);
    document.querySelectorAll("#m-rows tr").forEach((tr) =>
      tr.classList.toggle("selected", tr.dataset.id === r.id));
    toast("模型已保存");
  } else toast(r.error, true);
});

$("m-test").addEventListener("click", async () => {
  const url = $("m-url").value.trim(), key = $("m-key").value, model = $("m-model").value.trim();
  if (!url || !model) { toast("请填写接口地址和模型 ID", true); return; }
  $("m-test").disabled = true; $("m-test").textContent = "测试中…";
  try {
    const r = await api.test_model(url, key, model);
    if (r.ok) toast(r.message);
    else toast(r.message, true);
  } finally {
    $("m-test").disabled = false; $("m-test").textContent = "测试连接";
  }
});

/* ---------------- init ---------------- */
const APP_VERSION = "v2.5.7";

(async function init() {
  try {
    await readyPromise;
    $("ver").textContent = APP_VERSION;
    $("side-ver").textContent = APP_VERSION;
    $("about-ver").textContent = `${APP_VERSION} · AGPL-3.0 开源`;
    const r = await api.get_settings();
    if (r.ok) {
      state.settings = r.settings;
      if (r.settings.sticker_root) $("path").value = r.settings.sticker_root;
      applyColWidths(r.settings.col_widths);
      fillModelSelect(r.settings);
      startPolling();
      if (r.settings.sticker_root) doScan();
    }
  } catch (e) {
    window.__lastError = String(e && e.message || e);
  } finally {
    window.__initDone = true;
  }
})();
