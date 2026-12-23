"use strict";

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];
const supplierKind = "供应商 EU GMP";
const supplierFields = ["manufacturer", "site", "issuer", "inspection_date", "issued_date", "reference_date"];
const pages = {
  cpp: ["CPP 证书", "按国家或产品名称查找药品出口销售证明", "搜索国家、品名、规格或证书号"],
  other: ["其他资质", "查找 GMP、营业执照、生产许可证与 ISO 等资质文件", "搜索国家、证书类型或车间号"],
  supplier: [supplierKind, "按供应商、生产场地、品种、车间或证书编号查询", "搜索供应商、场地或生产范围"],
  review: ["待复核", "查看识别结果，核对有效期、国家和拆分页码", "搜索待复核证书"],
  expired: ["过期档案", "按需查询过期证书，超过有效期五年的文件自动清理", "搜索过期证书"],
};
const state = {view: "cpp", version: "", current: 1, items: [], request: 0, selected: null};
const pageSize = 12;
let debounce;
let toastTimeout;

function node(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

function setView(view) {
  if (!Object.hasOwn(pages, view)) view = "cpp";
  state.view = view;
  state.version = "";
  state.current = 1;
  const [title, subtitle, placeholder] = pages[view];
  $("#page-title").textContent = title;
  $("#breadcrumb").textContent = title;
  $("#document-column").textContent = view === "supplier" ? "供应商 / 证书" : "证书 / 产品";
  $("#country-column").textContent = view === "supplier" ? "签发国家 / 机构" : "国家 / 地区";
  $("#expiry-column").textContent = view === "supplier" ? "有效期 / 参考日" : "有效期至";
  $("#subtitle").textContent = subtitle;
  $("#query").value = "";
  $("#query").placeholder = placeholder;
  $("#clear").hidden = true;
  $("#kind").value = "";
  $("#kind").hidden = !["other", "expired"].includes(view);
  for (const kind of ["CPP", supplierKind]) {
    const option = $$("#kind option").find((entry) => entry.value === kind);
    if (view === "expired" && !option) $("#kind").insertBefore(new Option(kind, kind), $("#kind").options[1]);
    if (view !== "expired") option?.remove();
  }
  for (const button of $$("[data-view]")) {
    if (button.dataset.view === view) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  showVersion();
  refresh();
}

function showVersion() {
  for (const button of $$("[data-version]")) {
    button.setAttribute("aria-pressed", String(button.dataset.version === state.version));
  }
}

async function refresh() {
  const request = ++state.request;
  const query = new URLSearchParams({
    view: state.view, q: $("#query").value.trim(), version: state.version, kind: $("#kind").value,
  });
  try {
    const response = await fetch("/api/certificates?" + query);
    if (!response.ok) throw new Error("本地证书库连接失败");
    const data = await response.json();
    if (request !== state.request) return;
    state.items = data.items;
    for (const [key, count] of Object.entries(data.counts)) {
      $("#nav-" + key).textContent = count ? count : "";
    }
    $("#nav-supplier").textContent = data.supplier_count || "";
    $("#organization").textContent = data.organization || "";
    $("#organization").hidden = !data.organization;
    const waiting = data.jobs.filter(job => ["pending", "error"].includes(job.state)).length;
    if (waiting) $("#nav-review").textContent = data.counts.review + waiting;
    $("#intake-mode").textContent = waiting ? `${waiting} 份投递受阻 · 查看待复核`
      : data.ai_review ? "自动入库 · Codex 已启用" : "投递 OFD 或 PDF 后自动入库";
    if (data.pending_reviews && data.ai_review) {
      const retry = data.next_review * 1000 > Date.now()
        ? "预计 " + new Date(data.next_review * 1000).toLocaleTimeString("zh-CN") + " 自动重试"
        : "后台将自动补核";
      $("#intake-mode").textContent = data.pending_reviews + " 份待补核 · 查看待复核";
      data.jobs.push({name: "Codex", message: data.pending_reviews + " 份待补核，" + retry + "。无需重新投递。"});
    }
    renderJobs(data.jobs, data.scanning);
    renderRows();
    if (state.view === "review" && waiting && !data.items.length) {
      $("#result-count").textContent = `${waiting} 份投递受阻`;
      $("#empty").hidden = true;
    }
  } catch (error) {
    if (request !== state.request) return;
    $("#table-frame").hidden = true;
    $("#empty").hidden = false;
    $("#empty strong").textContent = error.message;
    $("#empty p").textContent = "页面会自动重新连接。";
  }
}

function renderJobs(jobs, scanning) {
  const status = $("#jobs");
  status.replaceChildren();
  status.hidden = state.view !== "review" || (!jobs.length && !scanning);
  if (status.hidden) return;
  status.append(node("strong", "", scanning ? "正在扫描投递文件夹" : "投递处理状态"));
  for (const job of jobs) {
    status.append(node("p", "", job.name + " · " + job.message));
  }
}

function countryCell(names) {
  const cell = node("td", "country-cell");
  const countries = names.split(/[、，,]/).map((name) => name.trim()).filter(Boolean);
  if (!countries.length) {
    cell.append(node("span", "doc-meta", "—"));
    return cell;
  }
  const words = $("#query").value.trim().split(/[\s、，,]+/).filter(Boolean);
  const matches = countries.filter((name) => words.some((word) => name.includes(word)));
  const ordered = [...new Set([...matches, ...countries])];
  const group = node("div", "country-list");
  group.title = countries.join("、");
  for (const name of ordered.slice(0, 3)) {
    group.append(node("span", matches.includes(name) ? "country match" : "country", name));
  }
  if (ordered.length > 3) {
    const more = node("span", "country more", "+" + (ordered.length - 3));
    more.setAttribute("aria-label", countries.join("、"));
    group.append(more);
  }
  cell.append(group);
  return cell;
}

function rowFor(item) {
  const row = node("tr");
  const documentCell = node("td", "doc-cell");
  const doc = node("div", "doc");
  const mark = node("span", "doc-mark", "▤");
  mark.setAttribute("aria-hidden", "true");
  const info = node("div");
  const title = node("button", "doc-title", item.title);
  title.type = "button";
  title.addEventListener("click", () => openDetail(item));
  const meta = [];
  if (item.kind !== "CPP" && state.view !== "supplier") meta.push(item.kind);
  if (item.number) meta.push(item.number);
  meta.push(item.last_page - item.first_page + 1 + " 页");
  info.append(title, node("span", "doc-meta", meta.join(" · ")));
  if (state.view === "review" && item.note) {
    info.append(node("span", "doc-meta", item.note));
  }
  if (item.kind === supplierKind && item.site) info.append(node("span", "doc-meta supplier-site", item.site));
  if (item.kind === supplierKind && /仅供[^，。\r\n]*(备案|存档)/.test(item.note)) {
    info.append(node("span", "doc-meta", "仅限备案使用"));
  }
  doc.append(mark, info);
  documentCell.append(doc);
  const version = node("td");
  const tone = {"海牙认证": " auth", "公证件": " notary"}[item.version] || "";
  version.append(node("span", "badge" + tone, item.version));
  const reference = !item.expiry && item.kind === supplierKind && item.reference_date;
  const date = node("td", "expiry" + (state.view === "expired" ? " past" : ""),
    item.expiry || reference || (["review", "date_pending"].includes(item.state) ? "待确认" : "无固定有效期"));
  if (reference) date.append(node("span", "doc-meta", "检查参考日"));
  const controls = node("td");
  const actions = node("div", "actions");
  const preview = node("a", "", "查看");
  preview.href = "/pdf/" + item.id;
  preview.target = "_blank";
  preview.rel = "noopener";
  preview.setAttribute("aria-label", "查看 " + item.title + " PDF");
  const copy = node("button", "copy");
  copy.type = "button";
  if (state.view === "review") {
    copy.textContent = "复核";
    copy.addEventListener("click", () => openDetail(item));
  } else {
    const icon = node("span", "copy-icon");
    icon.setAttribute("aria-hidden", "true");
    copy.append(icon, "复制文件");
    copy.addEventListener("click", async () => {
      copy.disabled = true;
      try {
        await post("copy/" + item.id);
        toast("已复制 PDF 文件，可在资源管理器或支持粘贴文件的应用中按 Ctrl+V。");
      } catch (error) {
        toast(error.message, true);
      } finally {
        copy.disabled = false;
      }
    });
  }
  actions.append(preview, copy);
  controls.append(actions);
  const country = countryCell(item.countries);
  if (state.view === "supplier" && item.issuer) country.append(node("span", "doc-meta", item.issuer));
  row.append(documentCell, country);
  if (!$("#workshop-column").hidden) {
    const workshop = node("td", "workshop-cell");
    const text = node("div", "workshop-text", item.workshops || "未录入");
    workshop.append(text);
    if (item.workshops) {
      text.title = item.workshops;
      const fullScope = node("button", "scope-button", "完整范围");
      fullScope.type = "button";
      fullScope.setAttribute("aria-label", "查看 " + item.title + " 的完整范围");
      fullScope.addEventListener("click", () => {
        openDetail(item);
        $("#detail-form").elements.workshops.focus();
      });
      workshop.append(fullScope);
    }
    row.append(workshop);
  }
  row.append(version, date, controls);
  return row;
}

function renderRows() {
  const count = state.items.length;
  const last = Math.max(1, Math.ceil(count / pageSize));
  state.current = Math.max(1, Math.min(state.current, last));
  const offset = (state.current - 1) * pageSize;
  $("#workshop-column").hidden = !["other", "supplier"].includes(state.view)
    && !state.items.some((item) => item.kind !== "CPP");
  $("#rows").replaceChildren(...state.items.slice(offset, offset + pageSize).map(rowFor));
  $("#result-count").textContent = "共 " + count + " 份";
  $("#table-frame").hidden = count === 0;
  $("#empty").hidden = count > 0;
  if (!count) {
    const filtered = $("#query").value.trim() || state.version || $("#kind").value;
    $("#empty strong").textContent = filtered ? "没有匹配的证书" : {
      cpp: "暂无 CPP 证书", other: "暂无其他资质", review: "暂无待复核证书", expired: "暂无过期证书",
      supplier: "暂无供应商 EU GMP 证书",
    }[state.view];
    $("#empty p").textContent = filtered ? "试试缩短关键词或切换筛选条件。" : "";
  }
  $("#pagination").hidden = last === 1;
  $("#prev").disabled = state.current === 1;
  $("#next").disabled = state.current === last;
  $("#page-number").textContent = state.current + " / " + last;
  $("#page-range").textContent = "显示第 " + (offset + 1) + "–" + Math.min(offset + pageSize, count) + " 份";
}

function openDetail(item) {
  state.selected = item;
  const review = item.state === "review";
  $("#detail-title").textContent = review ? "复核证书" : "证书信息";
  $("#detail-source").textContent = item.source_name + " · 来源第 " + item.first_page + "–" + item.last_page + " 页";
  $("#detail-pdf").href = "/pdf/" + item.id;
  $("#review-note").hidden = !item.note;
  $("#review-note").textContent = item.note;
  const matches = item.matches || [];
  const list = $("#duplicate-list");
  list.hidden = !matches.length;
  list.replaceChildren();
  for (const existing of matches) {
    const link = node("a", "", "查看库内 PDF ↗");
    link.href = "/pdf/" + existing.id;
    link.target = "_blank";
    link.rel = "noopener";
    const keep = node("button", "secondary", "保留库内这份");
    keep.type = "button";
    keep.addEventListener("click", async () => {
      if (!confirm("确认是同一份证书？将移除当前待复核件和不再共用的来源文件，保留库内的「" + existing.title + "」。")) return;
      keep.disabled = true;
      try {
        const result = await post("duplicate/" + item.id, {keep: existing.id});
        $("#detail").close();
        toast(result.message);
        refresh();
      } catch (error) {
        keep.disabled = false;
        $("#review-note").hidden = false;
        $("#review-note").textContent = error.message;
      }
    });
    list.append(node("strong", "", "库内相似证书 · " + existing.title),
      node("p", "", [existing.number, existing.version, existing.expiry || "到期日未确认", existing.countries].filter(Boolean).join(" · ")),
      link, "　", keep, node("hr"));
  }
  $("#distinct-field").hidden = !matches.length;
  $("#split-form").hidden = !review || item.first_page === item.last_page;
  $("#breaks").value = "";
  const form = $("#detail-form");
  form.elements.distinct.checked = false;
  for (const name of ["title", "kind", "version", "countries", "number", "expiry", "workshops", ...supplierFields]) {
    form.elements[name].value = item[name] || "";
  }
  $("#workshop-field").hidden = item.kind === "CPP";
  $("#supplier-fields").hidden = item.kind !== supplierKind;
  form.elements.no_expiry.checked = item.state === "active" && !item.expiry;
  form.elements.date_pending.checked = item.state === "date_pending";
  $("#detail").showModal();
}

async function post(action, data = {}) {
  const response = await fetch("/api/" + action, {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-Certificate-Library": "1"},
    body: JSON.stringify(data),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "操作失败");
  return result;
}

function toast(message, error = false) {
  const target = $("#toast");
  target.textContent = message;
  target.hidden = false;
  target.classList.toggle("error", error);
  clearTimeout(toastTimeout);
  toastTimeout = setTimeout(() => { target.hidden = true; }, 4200);
}

function queryChanged() {
  state.current = 1;
  $("#clear").hidden = !$("#query").value;
  clearTimeout(debounce);
  debounce = setTimeout(refresh, 110);
}

$("#query").addEventListener("input", queryChanged);
$("#search-form").addEventListener("submit", (event) => {
  event.preventDefault();
  clearTimeout(debounce);
  state.current = 1;
  refresh();
});
$("#clear").addEventListener("click", () => {
  $("#query").value = "";
  $("#query").focus();
  queryChanged();
});
for (const button of $$("[data-view]")) {
  button.addEventListener("click", () => { location.hash = button.dataset.view; });
}
for (const button of $$("[data-version]")) {
  button.addEventListener("click", () => {
    state.version = button.dataset.version;
    state.current = 1;
    showVersion();
    refresh();
  });
}
$("#kind").addEventListener("change", () => { state.current = 1; refresh(); });
$("#prev").addEventListener("click", () => { state.current--; renderRows(); });
$("#next").addEventListener("click", () => { state.current++; renderRows(); });
$("#scan").addEventListener("click", async () => {
  try {
    const result = await post("scan");
    toast(result.message);
    setTimeout(refresh, 350);
  } catch (error) {
    toast(error.message, true);
  }
});
$("#close-detail").addEventListener("click", () => $("#detail").close());
const expiryFields = $("#detail-form").elements;
expiryFields.kind.addEventListener("change", () => {
  $("#workshop-field").hidden = expiryFields.kind.value === "CPP";
  $("#supplier-fields").hidden = expiryFields.kind.value !== supplierKind;
});
for (const [choice, alternate] of [["no_expiry", "date_pending"], ["date_pending", "no_expiry"]]) {
  expiryFields[choice].addEventListener("change", () => {
    if (expiryFields[choice].checked) {
      expiryFields.expiry.value = "";
      expiryFields[alternate].checked = false;
    }
  });
}
expiryFields.expiry.addEventListener("change", () => {
  if (expiryFields.expiry.value) {
    expiryFields.no_expiry.checked = false;
    expiryFields.date_pending.checked = false;
  }
});
$("#detail-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const data = Object.fromEntries(new FormData(form).entries());
  data.no_expiry = form.elements.no_expiry.checked;
  data.date_pending = form.elements.date_pending.checked;
  data.distinct = form.elements.distinct.checked;
  try {
    const result = await post("edit/" + state.selected.id, data);
    $("#detail").close();
    toast(result.message);
    refresh();
  } catch (error) {
    toast(error.message, true);
    $("#distinct-field").hidden = false;
    $("#review-note").textContent = error.message;
    $("#review-note").hidden = false;
  }
});
$("#split").addEventListener("click", async () => {
  const breaks = $("#breaks").value.trim().split(/[\s，,、]+/).filter(Boolean).map(Number);
  try {
    const result = await post("split/" + state.selected.id, {breaks});
    $("#detail").close();
    toast(result.message);
    refresh();
  } catch (error) {
    $("#review-note").textContent = error.message;
    $("#review-note").hidden = false;
  }
});
window.addEventListener("hashchange", () => setView(location.hash.slice(1)));
setView(location.hash.slice(1));
setInterval(() => { if (!$("#detail").open && !document.hidden) refresh(); }, 12000);
