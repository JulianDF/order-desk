// Order desk front end. The server owns all state and every rule: this file only
// fetches, renders what the API returns and calls the endpoints it lists as allowed.
import { api, get, post, upload, download, ApiError } from "./api.js";
import { h, esc, toText } from "./html.js";
import {
  icon, money, num, setCurrency, currencyCode, clock, dateLabel, initials, titleCase, baseUnitName, unitSummary, pill,
} from "./format.js";

const POLL_MS = 3000;
const POLL_MAX_MS = 15000;
const $app = document.getElementById("app");
const $modal = document.getElementById("modal-root");

const st = {
  app: null,
  brand: null,
  view: "inbox",
  channel: "all",
  status: "open",
  search: "",
  list: { items: [], counts: {} },
  selected: null,
  detail: null,
  loadingDetail: false,
  products: [],
  catalog: null,
  catalogSearch: "",
  category: "All",
  catalogTotal: null,
  submitted: [],
  connections: [],
  users: [],
  passwordUser: null,
  activity: [],
  customers: null,
  mobileDetail: false,
  drafts: {},
  busy: false,
};
let toastTimer;
let returnFocus;
let searchTimer;
let polling = false;
// Raised each time an action's response replaces the shown request. A page load that began
// before then is older than what is shown and is dropped (see loadDetail).
let detailEpoch = 0;

const channelLabels = { whatsapp: "WhatsApp", email: "Email", web: "Website" };
const has = (d, name) => !!d && d.actions.includes(name);
const demo = () => !!(st.app && st.app.demo_mode);
// Demo mode calls no model, so its drafts are not called AI drafts.
const draftName = () => (demo() ? "sample draft" : "AI draft");
// The server refuses admin endpoints for a clerk; the page just does not offer them.
const isAdmin = () => !!(st.app && st.app.user && st.app.user.role === "admin");

// ---------------------------------------------------------------- feedback

function toast(text) {
  const el = document.getElementById("toast");
  el.textContent = text;
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 4200);
}

/** Runs an API call. Errors show the API's own text; on a refused or failed action the
 * server may have recorded something, so the detail and list are fetched again. */
async function attempt(fn, { reload = true, onError = null } = {}) {
  if (st.busy) {
    toast("Please wait, the previous action is still running.");
    return null;
  }
  st.busy = true;
  document.body.classList.add("is-busy");
  try {
    return await fn();
  } catch (err) {
    if (!(err instanceof ApiError)) throw err;
    if (err.status !== 401) (onError || toast)(err.message);
    if (reload && [409, 422, 502].includes(err.status)) await refreshQuiet();
    return null;
  } finally {
    st.busy = false;
    document.body.classList.remove("is-busy");
  }
}

async function refreshQuiet() {
  try {
    await Promise.all([loadList(), st.selected ? loadDetail(st.selected, { quiet: true }) : null]);
  } catch {
    /* the error was already shown */
  }
  render();
}

// ---------------------------------------------------------------- data

function listQuery() {
  const p = new URLSearchParams({ channel: st.channel, status: st.status });
  if (st.search.trim()) p.set("q", st.search.trim());
  return p.toString();
}

async function loadList() {
  st.list = await get(`/api/requests?${listQuery()}`);
}

async function loadDetail(id, { quiet = false } = {}) {
  if (!quiet) st.loadingDetail = true;
  const epoch = detailEpoch;
  try {
    const d = await get(`/api/requests/${encodeURIComponent(id)}`);
    // An action answered while this was loading: its response is newer, and its version is
    // the one the next action must send. A poll must never put an older version back.
    const older = epoch !== detailEpoch && st.detail && st.detail.id === id;
    if (st.selected === id && !older) st.detail = d;
  } finally {
    st.loadingDetail = false;
  }
}

async function loadSubmitted() {
  st.submitted = (await get("/api/requests?status=submitted")).items;
}

async function loadCatalog() {
  const p = new URLSearchParams({ limit: "200" });
  if (st.catalogSearch.trim()) p.set("q", st.catalogSearch.trim());
  if (st.category !== "All") p.set("category", st.category);
  st.catalog = await get(`/api/catalog?${p}`);
}

async function loadProducts() {
  const all = await get("/api/catalog?limit=1000");
  st.products = all.products;
  st.catalogTotal = all.total;
}

async function loadCustomers() {
  if (!st.customers) st.customers = await get("/api/customers");
  return st.customers;
}

async function enterView(view) {
  st.view = view;
  st.mobileDetail = false;
  if (view === "submitted") await loadSubmitted();
  else if (view === "catalog") await loadCatalog();
  else if (view === "activity") st.activity = await get("/api/activity");
  else await loadList();
}

async function selectRequest(id) {
  st.selected = id;
  st.view = "inbox";
  st.mobileDetail = true;
  st.detail = null;
  render();
  await loadDetail(id);
  render();
  document.getElementById("main")?.scrollIntoView({ block: "start" });
}

/** Replaces the shown request with an action's response and refreshes the list. */
async function applyDetail(d) {
  if (d && d.id === st.selected) {
    st.detail = d;
    detailEpoch += 1;
  }
  await loadList();
  if (st.view === "submitted") await loadSubmitted();
}

// ---------------------------------------------------------------- brand

function applyBrand(brand) {
  st.brand = brand;
  const old = document.querySelector('link[href^="/brand.css"]');
  const fresh = document.createElement("link");
  fresh.rel = "stylesheet";
  fresh.href = `/brand.css?v=${Date.now()}`;
  fresh.addEventListener("load", () => old?.remove());
  document.head.appendChild(fresh);
  const favicon = document.querySelector('link[rel="icon"]');
  if (favicon) favicon.href = brand.logo_url;
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.content = brand.colors.primary;
  document.title = `${brand.name} · Order desk`;
  render();
}

// ---------------------------------------------------------------- shell

function brandBlock() {
  const b = st.brand || { name: "", tagline: "", logo_url: "/brand/logo" };
  return h`<a class="brand" href="/" aria-label="${b.name} order desk home"><img class="brand-logo" src="${b.logo_url}" alt=""><span><span class="brand-name">${b.name}</span><span class="brand-sub">${b.tagline}</span></span></a>`;
}

function render() {
  const old = document.activeElement;
  const focusId = old && old.id && $app.contains(old) ? old.id : null;
  const caret = old && typeof old.selectionStart === "number" ? old.selectionStart : null;
  const oldAction = old?.dataset?.action;
  const oldValue = old?.dataset?.value;
  const oldLine = old?.dataset?.line;
  const queueScroll = document.querySelector(".queue-list")?.scrollTop ?? 0;
  const messagesScroll = document.querySelector(".messages")?.scrollTop ?? 0;
  const counts = st.list.counts || {};
  const nav = [
    ["inbox", "Shared inbox", counts.open ?? ""],
    ["submitted", "Submitted", counts.submitted ?? ""],
    ["catalog", "Catalog", st.catalogTotal ?? ""],
    ["activity", "Activity", ""],
  ];
  const pages = { inbox: "Order desk", submitted: "Submitted orders", catalog: "Product catalog", activity: "Workspace activity" };
  const user = (st.app && st.app.user && st.app.user.username) || "";
  const b = st.brand || { name: "" };
  $app.innerHTML = toText(h`<div class="shell">
    <aside class="sidebar">${brandBlock()}
      <div class="workspace-label">WORKSPACE</div>
      <nav aria-label="Workspace">${nav.map(([v, label, count]) => h`<button aria-label="${label}${count !== "" ? ` ${count}` : ""}" class="nav-item ${st.view === v ? "active" : ""}" data-action="view" data-value="${v}" ${st.view === v ? trustedAttr("aria-current=\"page\"") : ""}>${icon(v)}<span>${label}</span>${count !== "" ? h`<small>${count}</small>` : ""}</button>`)}</nav>
      <div class="sidebar-bottom">
        <button class="nav-item" aria-label="Connections" data-action="connections">${icon("settings")}<span>Connections</span></button>
        ${isAdmin() ? h`<button class="nav-item" aria-label="Branding" data-action="branding">${icon("palette")}<span>Branding</span></button><button class="nav-item" aria-label="Users" data-action="users">${icon("users")}<span>Users</span></button>` : ""}
        <button class="nav-item" aria-label="Help" data-action="about">${icon("note")}<span>Help</span></button>
        <div class="user"><span class="avatar">${initials(user)}</span><span>${user}<small>${isAdmin() ? "Admin" : "Clerk"}</small></span></div>
        <button class="nav-item logout-btn" aria-label="Log out" data-action="logout">${icon("logout")}<span>Log out</span></button>
      </div>
    </aside>
    <div class="workspace"><header class="topbar"><div class="breadcrumb">${b.name} <span>/</span><span class="desktop-page-name">${pages[st.view]}</span><select id="mobile-view" class="mobile-view" aria-label="Workspace page">${nav.map(([v]) => h`<option value="${v}" ${st.view === v ? trustedAttr("selected") : ""}>${{ inbox: "Inbox", submitted: "Submitted", catalog: "Catalog", activity: "Activity" }[v]}</option>`)}</select></div>
      <div class="top-right">${demo() ? h`<span class="demo-badge">Demo mode</span>` : ""}<span class="date-label">${dateLabel()}</span>${demo() && isAdmin() ? h`<button class="text-btn header-reset" data-action="reset">${icon("refresh")} Reset demo data</button>` : ""}<button class="help-button" data-action="about">${icon("note")} Help</button><button class="help-button" data-action="logout">${icon("logout")} Log out</button></div></header>
      <main id="main" tabindex="-1">${st.view === "inbox" ? inbox() : st.view === "catalog" ? catalogView() : st.view === "submitted" ? submittedView() : activityView()}</main>
    </div></div>`);
  if (focusId) {
    const el = document.getElementById(focusId);
    if (el) {
      el.focus({ preventScroll: true });
      if (caret !== null && ["text", "search"].includes(el.type)) {
        try { el.setSelectionRange(caret, caret); } catch { /* not a text field */ }
      }
    }
  } else if (oldAction) {
    const controls = [...$app.querySelectorAll("[data-action]")];
    const el = controls.find((x) => x.dataset.action === oldAction && x.dataset.value === oldValue && x.dataset.line === oldLine && !x.disabled && x.getClientRects().length);
    el?.focus({ preventScroll: true });
  }
  const ql = document.querySelector(".queue-list");
  if (ql) ql.scrollTop = queueScroll;
  const ms = document.querySelector(".messages");
  if (ms) ms.scrollTop = messagesScroll;
}

// Attributes that are fixed strings from this file (never data).
function trustedAttr(text) {
  return h([text]);
}

function pageHead(title, sub, action = "") {
  return h`<div class="page-head"><div><h1>${title}</h1>${sub ? h`<p>${sub}</p>` : ""}</div>${action}</div>`;
}

// ---------------------------------------------------------------- inbox

function inbox() {
  const c = st.list.counts || {};
  const ok = c.connections_ok !== false;
  const action = h`<div class="section-tools"><button class="btn dark" data-action="refresh">${icon("refresh")} Refresh inbox</button>${demo() ? h`<button class="btn" data-action="arrival">${icon("plus")} Simulate incoming message</button>` : ""}</div>`;
  return h`${pageHead("Order desk", "", action)}
    <div class="overview"><div class="overview-item"><span class="overview-icon">${icon("inbox")}</span><span><strong>${c.open ?? 0}</strong><small>Open requests</small></span></div><div class="overview-item"><span class="overview-icon mint">${icon("check")}</span><span><strong>${c.clear_for_review ?? 0}</strong><small>Clear for review</small></span></div><div class="overview-item"><span class="overview-icon amber">${icon("clock")}</span><span><strong>${c.awaiting_reply ?? 0}</strong><small>Awaiting a reply</small></span></div><button class="channel-health" data-action="connections"><span class="status-dot ${ok ? "" : "paused"}"></span><span>${ok ? "All connections available" : "Connection paused or failing"}<small>WhatsApp · Email · Website · ERP</small></span>${icon("arrow")}</button></div>
    <div class="inbox-layout ${st.mobileDetail ? "mobile-detail" : ""}"><section class="queue" aria-label="Incoming requests"><div class="queue-head"><h2>Shared inbox <span>${c.open ?? 0}</span></h2><label class="searchbox">${icon("search")}<input id="queue-search" type="search" placeholder="Search customer or request" aria-label="Search requests" value="${st.search}"></label>
    <div class="channel-tabs" role="group" aria-label="Filter by channel">${["all", "whatsapp", "email", "web"].map((ch) => h`<button data-action="channel" data-value="${ch}" class="${st.channel === ch ? "active" : ""}" aria-pressed="${st.channel === ch}">${ch === "all" ? "All channels" : h`${icon(ch)}<span>${channelLabels[ch]}</span>`}</button>`)}</div>
    <label class="queue-filter">Show <select id="status-filter" aria-label="Filter requests by status">${[["open", "Open requests"], ["checks", "Needs attention"], ["waiting", "Awaiting reply"], ["held", "On hold"], ["submitted", "Submitted"], ["linked", "Linked duplicates"], ["all", "All requests"]].map(([v, t]) => h`<option value="${v}" ${st.status === v ? trustedAttr("selected") : ""}>${t}</option>`)}</select></label></div>
    <div class="queue-list">${queueRows()}</div></section>
    <section class="detail" aria-label="Selected request">${detail()}</section></div>`;
}

function queueRows() {
  const rows = st.list.items;
  if (!rows.length) {
    return h`<div class="empty small">${icon("inbox")}<h3>No matching requests</h3><p>Try another channel, status or customer.</p><button class="text-btn" data-action="clearfilters">Clear filters</button></div>`;
  }
  return rows.map((r) => h`<button class="queue-row ${r.id === st.selected ? "selected" : ""}" data-action="select" data-value="${r.id}" aria-pressed="${r.id === st.selected}"><div class="row-top"><span class="channel-icon ${r.channel}">${icon(r.channel)}</span><strong>${r.customer ? r.customer.name : "Unrecognized customer"}</strong><time>${clock(r.received_at)}</time></div><h3>${r.subject}</h3><p dir="auto">${r.preview}</p><div class="row-bottom">${pill(r.badge, r.status)}<span>${r.id}</span></div></button>`);
}

function detail() {
  const d = st.detail;
  if (!d) {
    if (st.loadingDetail) return h`<div class="empty small"><p>Loading request…</p></div>`;
    return h`<div class="empty">${icon("inbox")}<h2>Select a request</h2><p>Choose a request from the shared inbox to review its draft order.</p></div>`;
  }
  const locked = d.status === "submitted" || d.status === "linked";
  const c = d.customer;
  const dup = d.duplicate;
  const stale = !locked && has(d, "refresh_stock") && (d.stock_stale || !d.stock_checked_at);
  const ownerValue = st.drafts[`owner:${d.id}`] ?? d.owner;
  return h`<div class="detail-header"><button class="mobile-back text-btn" data-action="back">${icon("back")} Inbox</button><div class="request-meta"><span class="mono">${d.id}</span><span>Received ${clock(d.received_at)}</span>${pill(d.badge, d.status)}</div><div class="detail-title"><div><h2>${c ? c.name : "Identify this customer"}</h2><p>${d.subject}</p></div><label class="owner-label">Owner<input id="owner" type="text" maxlength="100" placeholder="Unassigned" aria-label="Request owner" value="${ownerValue}" ${has(d, "assign_owner") ? "" : trustedAttr("disabled")}></label></div></div>
    ${d.reconcile ? reconcilePanel(d) : ""}
    ${d.create_unresolved && !d.reconcile ? h`<div class="notice danger">${icon("alert")}<div><strong>The ERP did not answer the last attempt to create this order</strong><p>The ERP may already hold it, so this request is locked. Retry the handoff: it asks the ERP for the order first and creates it only if the ERP shows none.</p></div></div>` : ""}
    ${d.status === "submitted" ? submittedBanner(d) : ""}
    ${d.status === "linked" ? h`<div class="success-banner">${icon("link")}<div><strong>Linked to ${dup ? dup.of : "another request"}</strong><span>This conversation stays in the history. A second order was not created.</span></div>${dup ? h`<button class="btn" data-action="select" data-value="${dup.of}">Open original</button>` : ""}</div>` : ""}
    ${dup && !dup.resolved && !locked && !d.reconcile ? h`<div class="notice amber">${icon("link")}<div><strong>This may be the same order as ${dup.of}</strong><p>A request reference already seen on another channel.</p></div><button class="btn" data-action="duplicate">Compare</button></div>` : ""}
    ${!c && has(d, "pick_customer") ? h`<div class="notice amber">${icon("alert")}<div><strong>The sender is not linked to an account</strong><p>Confirm the customer before prices or an order can be approved.</p>${d.suggested_customer ? h`<p>${suggestedCustomerText(d)}</p><button class="btn" data-action="confirmcustomer" data-value="${d.suggested_customer.id}">Confirm ${d.suggested_customer.name}</button>` : ""}<label>Customer<select id="customer" aria-label="Select confirmed customer"><option value="">Choose an account…</option>${(st.customers || []).map((x) => h`<option value="${x.id}">${x.name}</option>`)}</select></label></div></div>` : ""}
    ${stale ? h`<div class="notice amber">${icon("refresh")}<div><strong>Stock snapshot needs checking</strong><p>Refresh stock before approving.</p></div><button class="btn" data-action="sync">Refresh stock</button></div>` : ""}
    <div class="detail-columns">${conversation(d, c, locked)}${draft(d, c, locked)}</div>`;
}

function suggestedCustomerText(d) {
  const name = h`<strong>${d.suggested_customer.name}</strong>`;
  if (d.channel === "email") return h`The sender address matches ${name}, but the email was not authenticated, so confirm it is this account.`;
  if (d.channel === "web") return h`The website form's details match ${name}. Anyone can type them, so confirm it is this account.`;
  return h`The sender matches ${name}. Confirm it is this account.`;
}

function reconcilePanel(d) {
  const number = st.drafts[`reconcile:${d.id}`] ?? d.erp_order_number ?? "";
  const can = has(d, "resolve_reconciliation");
  return h`<div class="notice danger reconcile-panel">${icon("alert")}<div><strong>Check this order in the ERP before going on</strong><p>${d.reconcile}</p><p>Nothing more is sent to the ERP or the customer until you record what the ERP holds.</p>
    ${can ? h`<form class="reconcile-form" data-form="reconcile"><label>ERP order kept for this request<input id="reconcile-number" type="text" name="number" maxlength="64" required autocomplete="off" placeholder="ERP order number" value="${number}"></label><div class="reconcile-choices"><button class="btn dark" type="submit">This ERP order is the right one</button>${d.erp_order_number ? "" : h`<button class="btn" type="button" data-action="reconcilenone">No valid ERP order exists — reopen</button>`}</div></form>` : ""}</div></div>`;
}

function submittedBanner(d) {
  const conf = d.confirmation;
  const note = conf === "sent" ? " · Order number sent to the customer" : conf === "failed" ? " · Sending the order number to the customer failed" : "";
  const differs = d.erp_total_differs ? h`<span class="warn-line">The ERP recorded a total of ${money(d.erp_total)}; the approved total was ${money(d.submitted_total)}. Check the order in the ERP. The order number has not been sent to the customer.</span>` : "";
  const retry = d.confirmation_uncertain ? "Send again (may already have been delivered)" : d.erp_total_differs ? "Send confirmation" : "Retry confirmation";
  return h`<div class="success-banner">${icon("check")}<div><strong>Order ${d.erp_order_number} created</strong><span>ERP order created · ${money(d.submitted_total)} before tax${note}</span>${differs}</div>${has(d, "retry_confirmation") ? h`<button class="btn" data-action="retryconfirmation">${icon("refresh")} ${retry}</button>` : ""}${has(d, "export") ? h`<button class="btn" data-action="export">${icon("download")} Export</button>` : ""}</div>`;
}

function messageTop(m) {
  const kind = { clarification: "Clarification", reply: "Reply", confirmation: "Order confirmation" }[m.kind];
  return h`<span>${m.channel_label || channelLabels[m.channel] || ""}${kind ? ` · ${kind}` : ""}</span><time>${clock(m.at)}</time>`;
}

function conversation(d, c, locked) {
  return h`<section class="conversation"><div class="section-label"><h3>Conversation</h3></div><div class="contact-card"><span class="avatar pale">${c ? c.initials : "?"}</span><div><strong>${c ? c.contact || c.name : d.sender_name || d.sender || "Unknown sender"}</strong><span>${c ? c.name : "Account confirmation needed"}</span></div><span class="channel-icon ${d.channel}">${icon(d.channel)}</span></div>
    <div class="messages">${d.messages.map((m) => h`<div class="message ${m.direction === "out" ? "outgoing" : ""}"><div class="message-top">${messageTop(m)}</div><p dir="auto">${m.text}</p>${m.status === "failed" ? h`<p class="empty-line">Not sent: ${m.error || "the channel refused the message"}</p>` : ""}</div>`)}</div>
    ${!locked ? h`<div class="conversation-actions">${has(d, "send_clarification") ? h`<button class="btn" data-action="clarify">${icon("email")} Ask for clarification</button>` : ""}${d.status === "waiting" ? h`<div class="waiting-note">${icon("clock")} Awaiting the customer’s reply</div>` : d.awaiting_reply ? h`<div class="waiting-note">${icon("clock")} Their next message continues this request</div>` : ""}${has(d, "mark_answered") ? h`<button class="text-btn" data-action="answered">Customer answered another way</button>` : ""}${has(d, "check_for_reply") ? h`<button class="btn mint-btn" data-action="checkreply">Check for reply</button>` : ""}${has(d, "send_reply") ? h`<button class="text-btn" data-action="compose">Write a reply</button>` : ""}</div>` : ""}
    <details class="timeline"><summary>Request history <span>${d.events.length}</span></summary><ol>${d.events.map((e) => h`<li><time>${clock(e.at)}</time><span>${e.label}${actorTag(e)}</span></li>`)}</ol></details>
    <label class="internal-note">Internal note<textarea id="note" placeholder="Add context for your colleague…" ${has(d, "edit_notes") ? "" : trustedAttr("readonly")}>${st.drafts[`note:${d.id}`] ?? d.notes}</textarea></label></section>`;
}

function draft(d, c, locked) {
  const pending = d.drafting === "pending";
  const checks = d.checks;
  const blocked = d.issues;
  const basis = d.prices_basis === "list" ? "List prices (no customer account confirmed)" : `Customer price list${currencyCode() ? ` · ${currencyCode()}` : ""}`;
  return h`<section class="draft"><div class="section-label"><h3>${locked ? "Order record" : "Draft order"}</h3><span class="section-tools">${has(d, "redraft") ? h`<button class="text-btn" data-action="redraft">${icon("refresh")} Re-run ${draftName()}</button>` : ""}<span class="ai-label">✧ ${demo() ? "Sample draft" : "AI draft"}</span></span></div>
    <div class="order-context"><span>${icon("box")} ${c ? c.delivery || "Delivery pending" : "Delivery pending"}</span><span>${basis}</span></div>
    ${draftNote(d)}
    ${pending && !d.lines.length ? h`<div class="pending-lines"><span class="spinner"></span>${demo() ? "The sample draft is being prepared." : "The AI is drafting this order."} It will appear here in a moment.</div>` : ""}
    ${d.lines.map((l, i) => lineCard(d, l, i, locked))}
    ${has(d, "add_line") ? h`<button class="btn add-line" data-action="addline">${icon("plus")} Add order line</button>` : ""}
    <div class="order-total"><span>Order total <small>Before tax · no delivery charges</small></span><strong>${money(d.total)}</strong></div>
    ${!locked ? h`<div class="review-status ${blocked.length ? "" : "clear"}">${icon(blocked.length ? "alert" : "check")}<div><strong>${checks.length ? `${checks.length} ${checks.length === 1 ? "check" : "checks"} before this order can proceed` : blocked.length ? "Confirm the order lines" : "All lines checked"}</strong><span>${checks.length ? checks[0] : "Review the source, products, quantities and price list."}</span></div></div>
    ${has(d, "review_all") ? h`<button class="btn full" data-action="reviewall">${icon("check")} ${reviewAllLabel(d)}</button>` : ""}
    <label class="approval"><input id="approve" type="checkbox" ${d.approved ? trustedAttr("checked") : ""} ${has(d, "approve") || has(d, "unapprove") ? "" : trustedAttr("disabled")}><span>I have reviewed this order and approve its ERP handoff.</span></label>
    <div class="draft-footer">${has(d, "hold") ? h`<button class="text-btn" data-action="hold">Put on hold</button>` : has(d, "reopen") ? h`<button class="text-btn" data-action="reopen">Reopen request</button>` : h`<span></span>`}<button class="btn dark" data-action="handoff" ${has(d, "handoff") ? "" : trustedAttr("disabled")}>${d.handoff_label} ${icon("arrow")}</button></div>` : ""}
    </section>`;
}

function reviewAllLabel(d) {
  const skipped = d.lines.filter((l) => !l.reviewed && l.individual_review).length;
  if (!skipped) return "Review all clear lines";
  return `Review all clear lines (${skipped} ${skipped === 1 ? "line needs its" : "lines need their"} own review)`;
}

function aiTag(on, text = "AI note") {
  const label = demo() ? "Sample note" : text;
  const title = demo() ? "From the pre-written demo sample: check it against the message" : "Written by the AI draft: check it against the message";
  return on ? h`<span class="ai-tag" title="${title}">${label}</span>` : "";
}

function draftNote(d) {
  if (d.drafting === "pending" && d.lines.length) {
    return h`<div class="drafting-note"><span class="spinner"></span>${demo() ? "Sample draft" : "AI draft"} pending. This view updates when it finishes.</div>`;
  }
  if (d.drafting === "failed") {
    return h`<div class="drafting-note">${icon("alert")} The ${draftName()} failed. Re-run it, or add the lines by hand.</div>`;
  }
  if (d.drafting === "rate_limited") {
    return h`<div class="drafting-note">${icon("alert")} This sender sent more messages in the last hour than the order desk drafts automatically, so no ${draftName()} was run. Re-run it, or add the lines by hand.</div>`;
  }
  if (d.drafting === "unavailable") {
    return h`<div class="drafting-note">${icon("alert")} No AI model is configured. Add the order lines by hand.</div>`;
  }
  return "";
}

function lineCard(d, l, idx, locked) {
  const p = l.product;
  const blocks = l.issues;
  const baseName = baseUnitName(l.units);
  const unitBase = (l.units.find((u) => u.name === l.unit) || {}).base_units;
  const can = (name) => l.actions.includes(name);
  const pickable = !locked && can("pick_product");
  return h`<article class="line-card ${l.reviewed ? "reviewed" : ""} ${blocks.length && !locked ? "needs-check" : ""}"><div class="line-title"><span class="line-number">${String(idx + 1).padStart(2, "0")}</span><div><strong>${p ? p.name : "Unmatched request"}</strong><span class="mono">${p ? p.sku : "No catalog match"}</span></div>${!l.reviewed && !locked && l.individual_review ? h`<span class="line-tag" title="Review all skips this line">Review on its own</span>` : ""}${l.reviewed ? h`<span class="review-tick" title="Line reviewed">${icon("check")}</span>` : ""}</div>
    ${l.source ? h`<div class="source-quote"><span>FROM MESSAGE</span><q dir="auto">${l.source}</q></div>` : ""}
    ${pickable && !l.sku_confirmed && l.candidates.length ? h`<div class="candidate-picker"><p>${aiTag(l.reason_is_ai)}${l.reason}</p>${l.candidates.map((x) => h`<button class="candidate ${l.sku === x.sku ? "suggested" : ""}" data-action="product" data-line="${l.id}" data-value="${x.sku}"><span>${x.name}<small>${x.sku}${unitSummary(x.units) ? ` · ${unitSummary(x.units)}` : ""}</small></span><span>${l.sku === x.sku ? "Suggested" : "Select"}</span></button>`)}</div>` : ""}
    ${!p && !locked ? h`<div class="unsupported"><p>${l.reason ? h`${aiTag(l.reason_is_ai)}${l.reason}` : "Select a product only after confirming the request."}</p>${pickable ? h`<div class="line-fields"><label>Product<select id="pickproduct-${l.id}" data-field="pickproduct" data-line="${l.id}" aria-label="Choose a product for line ${idx + 1}"><option value="">Choose a product…</option>${st.products.map((x) => h`<option value="${x.sku}">${x.sku} · ${x.name}</option>`)}</select></label></div>` : ""}${has(d, "send_reply") ? h`<button class="btn" data-action="compose">Clarify unsupported item</button>` : ""}</div>` : ""}
    ${p ? h`<div class="line-fields"><label>Quantity<input id="qty-${l.id}" class="qty-input" data-field="qty" data-line="${l.id}" type="number" min="1" max="${st.app ? st.app.max_line_qty : 1000}" step="1" value="${l.qty ?? ""}" placeholder="?" ${can("set_quantity") ? "" : trustedAttr("disabled")}></label><label>Selling unit<select id="unit-${l.id}" data-field="unit" data-line="${l.id}" aria-label="Selling unit for line ${idx + 1}" ${can("set_unit") ? "" : trustedAttr("disabled")}>${unitOptions(l)}</select></label><div class="line-amount"><small>Line total</small><strong>${money(l.amount)}</strong></div></div>
    <div class="conversion">${num(l.base_qty)} ${baseName} <span>·</span> ${unitBase ? `${num(unitBase)} per ${l.unit}` : l.unit} <span>·</span> ${l.unit_price === null ? "no price" : `${money(l.unit_price)} / ${baseName.replace(/s$/, "")}`}</div>
    ${!locked ? h`<div class="stock-row ${l.short ? "stock-low" : ""}">${icon("box")} ${num(l.stock)} ${baseName} available ${can("substitute") ? h`<button class="text-btn" data-action="substitute" data-line="${l.id}">Review substitute ${icon("arrow")}</button>` : ""}</div>` : ""}` : ""}
    ${blocks.length && !locked ? h`<div class="line-blocks">${blocks.map((x) => h`<span>${icon("alert")} ${x}</span>`)}</div>` : ""}
    ${!locked && p ? h`<div class="line-actions">${can("confirm_unit") ? h`<button class="text-btn" data-action="confirmunit" data-line="${l.id}">Confirm ${l.unit}</button>` : ""}${can("confirm_quantity") ? h`<button class="text-btn" data-action="confirmqty" data-line="${l.id}">Confirm quantity</button>` : ""}${can("unlink") ? h`<button class="text-btn" data-action="unlinkline" data-line="${l.id}" title="Take this accessory off the line it was drafted for">Order on its own</button>` : ""}${can("remove") ? h`<button class="text-btn" data-action="removeline" data-line="${l.id}">Remove line</button>` : ""}<button class="line-review" data-action="reviewline" data-line="${l.id}" ${can("review") ? "" : trustedAttr("disabled")}>${icon("check")} ${l.reviewed ? "Reviewed" : "Confirm line"}</button></div>` : ""}
    ${!locked && !p && can("remove") ? h`<div class="line-actions"><button class="text-btn" data-action="removeline" data-line="${l.id}">Remove line</button></div>` : ""}
    ${l.substituted_from ? h`<div class="substitution-note">${icon("check")} Customer-approved alternative to ${l.substituted_from}</div>` : ""}
  </article>`;
}

function unitOptions(l) {
  const names = l.units.map((u) => u.name);
  if (l.unit && !names.includes(l.unit)) names.unshift(l.unit);
  return names.map((n) => h`<option ${n === l.unit ? trustedAttr("selected") : ""}>${n}</option>`);
}

// ---------------------------------------------------------------- other views

function catalogView() {
  const cat = st.catalog || { products: [], categories: [], total: 0 };
  const categories = ["All", ...cat.categories];
  const catIndex = (name) => Math.max(0, cat.categories.indexOf(name)) % 3;
  const sync = h`<button class="btn dark" data-action="synccatalog">${icon("refresh")} Sync catalog from the ERP</button>`;
  return h`${pageHead("Product catalog", cat.read_at ? `Read from the ERP at ${clock(cat.read_at)}` : "", sync)}<div class="catalog-tools"><label class="searchbox">${icon("search")}<input type="search" id="catalog-search" aria-label="Search product catalog" value="${st.catalogSearch}" placeholder="Search product name or SKU"></label><label>Category <select id="category">${categories.map((x) => h`<option ${st.category === x ? trustedAttr("selected") : ""}>${x}</option>`)}</select></label><span>${cat.total} products${cat.total > cat.products.length ? ` (showing ${cat.products.length})` : ""}</span></div>
    <div class="catalog-grid">${cat.products.map((p) => productCard(p, catIndex(p.category))).length ? cat.products.map((p) => productCard(p, catIndex(p.category))) : h`<div class="empty"><h2>No matching products</h2><p>Try a product name or SKU.</p></div>`}</div>`;
}

function productCard(p, variant) {
  const baseName = baseUnitName(p.units);
  const multi = Object.entries(p.units).filter(([, base]) => Number(base) > 1);
  const art = h`<svg viewBox="0 0 72 72" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${trustedShape()}</svg>`;
  return h`<article class="product-card"><div class="product-art ${variant ? `variant-${variant}` : ""}">${art}</div><div><span class="eyebrow">${p.category} · ${p.sku}</span><h2>${p.name}</h2><dl>${multi.map(([name, base]) => h`<div><dt>${titleCase(name)}</dt><dd>${num(base)} ${baseName}</dd></div>`)}<div><dt>Available</dt><dd>${num(p.stock)} ${baseName}</dd></div><div><dt>List price</dt><dd>${money(p.list_price)} / ${baseName.replace(/s$/, "")}</dd></div></dl>${p.substitutes.length ? h`<small>Approved substitutes: ${p.substitutes.join(", ")}</small>` : ""}${p.fits.length ? h`<small>Fits: ${p.fits.join(", ")}</small>` : ""}</div></article>`;
}

function trustedShape() {
  return h(['<path d="m12 27 7 27h34l7-27M10 26h52M18 21h36M21 36h30"/>']);
}

function submittedView() {
  const rows = st.submitted;
  return h`${pageHead("Submitted orders", "")}<div class="records">${rows.length ? rows.map((r) => h`<button class="record-row" data-action="select" data-value="${r.id}"><span class="record-icon">${icon("check")}</span><div><strong>${r.erp_order_number}</strong><span>${r.customer ? r.customer.name : "Unrecognized customer"} · ${r.id}</span></div><span>${money(r.submitted_total)}</span>${icon("arrow")}</button>`) : h`<div class="empty">${icon("box")}<h2>Your submitted orders will appear here.</h2><p>Review a request in the shared inbox and create an ERP order.</p><button class="btn dark" data-action="view" data-value="inbox">Open shared inbox ${icon("arrow")}</button></div>`}</div>`;
}

// Who caused an event: the clerk's username or "system"; older events have none.
function actorTag(e) {
  return e.actor ? h`<small class="event-actor">${e.actor}</small>` : "";
}

function activityView() {
  return h`${pageHead("Activity", "")}<div class="activity-list">${st.activity.length ? st.activity.map((e) => h`<div><span class="activity-dot"></span><time>${clock(e.at)}</time><p>${e.label}${actorTag(e)}</p></div>`) : h`<div><p>No activity yet.</p></div>`}</div>`;
}

// ---------------------------------------------------------------- dialogs

function dialog(title, body, footer = "") {
  returnFocus = document.activeElement;
  $modal.innerHTML = toText(h`<dialog class="modal" aria-labelledby="modal-title"><div class="modal-head"><div><span class="eyebrow">${((st.brand && st.brand.name) || "ORDER DESK").toUpperCase()} ORDER DESK</span><h2 id="modal-title">${title}</h2></div><button class="icon-btn" aria-label="Close dialog" data-action="close">${icon("close")}</button></div><div class="modal-body">${body}</div>${footer ? h`<div class="modal-footer">${footer}</div>` : ""}</dialog>`);
  const el = $modal.querySelector("dialog");
  el.addEventListener("cancel", (e) => { e.preventDefault(); closeDialog(); });
  el.addEventListener("click", (e) => {
    if (e.target === el) {
      const b = el.getBoundingClientRect();
      if (e.clientX < b.left || e.clientX > b.right || e.clientY < b.top || e.clientY > b.bottom) closeDialog();
    }
  });
  el.showModal();
  el.querySelector("[autofocus]")?.focus();
}

function closeDialog() {
  const el = $modal.querySelector("dialog");
  if (el && el.open) el.close();
  $modal.innerHTML = "";
  if (returnFocus && returnFocus.isConnected) returnFocus.focus();
}

function confirmDialog(title, text, actionLabel, action) {
  dialog(title, h`<p>${text}</p>`, h`<button class="btn" data-action="close">Cancel</button><button class="btn dark" data-action="${action}">${actionLabel}</button>`);
}

async function showConnections() {
  const run = async () => { st.connections = await get("/api/connections"); };
  if (!(await attempt(run, { reload: false }).then(() => st.connections.length))) return;
  renderConnections();
}

function renderConnections() {
  const detailText = (c) => (c.kind === "erp" ? "Stock, prices and order handoff" : "Incoming messages and replies");
  dialog("Connections", h`<p class="modal-intro">Manage incoming channels and the ERP connection.</p><div class="connection-list">${st.connections.map((c) => h`<div>${icon(c.kind === "erp" ? "box" : c.name)}<span><strong>${c.label}</strong><small>${detailText(c)}${c.configured ? "" : " · Not configured"}${!demo() && c.provider ? ` · ${c.provider}` : ""}</small>${c.problem ? h`<small class="problem">${c.problem}</small>` : ""}</span>${isAdmin() ? h`<button class="btn ${c.paused ? "mint-btn" : ""}" data-action="toggleconnection" data-value="${c.name}" ${c.configured ? "" : trustedAttr("disabled")}>${c.paused ? "Reconnect" : "Pause"}</button>` : ""}<span class="status-dot ${c.paused || c.problem ? "paused" : ""}"></span></div>`)}</div>`, h`${isAdmin() ? h`<button class="btn" data-action="branding">${icon("palette")} Branding</button>` : ""}<button class="btn dark" data-action="close">Close</button>`);
}

async function showUsers() {
  const list = await attempt(() => get("/api/users"), { reload: false });
  if (!list) return;
  st.users = list;
  renderUsers();
}

function renderUsers() {
  dialog("Users", h`<p class="modal-intro">The admin login comes from the server settings. Clerks added here can work the desk but cannot change users, branding or connections.</p>
    <div class="connection-list">${st.users.length ? st.users.map((u) => h`<div>${icon("users")}<span><strong>${u.username}</strong><small>Clerk · ${u.active ? "Active" : "Deactivated"}</small></span><button class="btn" data-action="userpassword" data-value="${u.id}">Reset password</button><button class="btn" data-action="toggleuser" data-value="${u.id}">${u.active ? "Deactivate" : "Reactivate"}</button><button class="btn" data-action="deleteuser" data-value="${u.id}">Delete</button><span class="status-dot ${u.active ? "" : "paused"}"></span></div>`) : h`<p>No users yet. Add the first one below.</p>`}</div>
    <form id="user-form" class="form-grid" data-form="user"><strong>Add a user</strong><div class="form-row"><label>User name<input type="text" name="username" maxlength="64" required autocomplete="off" autofocus></label><label>Password<input type="password" name="password" minlength="12" maxlength="256" required autocomplete="new-password"></label></div><small>User name: 3 to 64 letters, digits, dot, dash, underscore or @. Password: at least 12 characters.</small><div id="user-error" class="form-error" role="alert"></div></form>`,
  h`<button class="btn dark" type="submit" form="user-form">Add user</button><button class="btn" data-action="close">Close</button>`);
}

function showUserPassword(user) {
  st.passwordUser = user.id;
  dialog(`Reset password for ${user.username}`, h`<form id="userpw-form" class="form-grid" data-form="userpw"><p class="modal-intro">Signing in again is needed on every device this user is signed in on.</p><label>New password<input type="password" name="password" minlength="12" maxlength="256" required autocomplete="new-password" autofocus></label><div id="userpw-error" class="form-error" role="alert"></div></form>`,
  h`<button class="btn" data-action="users">Back</button><button class="btn dark" type="submit" form="userpw-form">Reset password</button>`);
}

function showBranding() {
  const b = st.brand;
  dialog("Branding", h`<form id="brand-form" class="form-grid" data-form="brand"><p class="modal-intro">Set the name, tagline, logo and colours shown across the order desk and the login page.</p>
    <div class="form-row"><label>Name<input type="text" name="name" maxlength="60" required value="${b.name}" autofocus></label><label>Tagline<input type="text" name="tagline" maxlength="80" value="${b.tagline}"></label></div>
    <div><strong>Colours</strong><div class="color-grid">${Object.entries(b.colors).map(([key, value]) => h`<label><input type="color" name="color:${key}" value="${expandHex(value)}" aria-label="${titleCase(key)}"><span>${titleCase(key)}</span></label>`)}</div></div>
    <div id="brand-error" class="form-error" role="alert"></div></form>
    <div class="logo-row"><img src="${b.logo_url}" alt="Current logo"><div><label for="logo-file"><strong>Logo</strong></label><input id="logo-file" type="file" accept="image/png,image/jpeg,image/webp,image/svg+xml"><small>PNG, JPEG, WebP or SVG, up to 1 MB. SVG files are sanitised.</small></div><button class="btn" data-action="uploadlogo">Upload logo</button></div>`,
  h`<button class="btn" data-action="resetbrand">Reset to default</button><button class="btn" data-action="close">Close</button><button class="btn dark" type="submit" form="brand-form">Save branding</button>`);
}

function expandHex(value) {
  const v = String(value).trim();
  if (/^#[0-9a-fA-F]{3}$/.test(v)) return `#${v[1]}${v[1]}${v[2]}${v[2]}${v[3]}${v[3]}`;
  return v;
}

function showSubstitute(d, l) {
  const c = d.customer;
  const p = l.product;
  const options = l.substitutes;
  dialog("Review an alternative", h`<p class="modal-intro">${p ? p.name : "This product"} is short. Only approved, compatible alternatives with enough stock appear here.</p>${options.length ? options.map((x) => h`<div class="alternative-card"><span class="eyebrow">APPROVED ALTERNATIVE · ${x.sku}</span><h3>${x.name}</h3><p>${num(x.stock)} ${baseUnitName(x.units)} available${unitSummary(x.units) ? ` · ${unitSummary(x.units)}` : ""}</p><div class="price-compare"><span>Current line<strong>${money(l.amount)}</strong></span><span>Alternative line<strong>${money(x.amount)}</strong></span></div><p>The changed product and price need ${c ? c.contact || c.name : "the customer"}’s agreement.</p><button class="btn dark" data-action="usesubstitute" data-line="${l.id}" data-value="${x.sku}">Use with customer approval ${icon("arrow")}</button></div>`) : h`<div class="info-box">No approved alternative can fulfill this quantity. Ask the customer about a different quantity or put the request on hold.</div>`}`);
}

function showDuplicate(d) {
  const dup = d.duplicate;
  const who = (x) => {
    const sender = x.sender_name ? `${x.sender_name} · ${x.sender}` : x.sender || "Unknown sender";
    return h`<dl class="compare-who"><div><dt>From</dt><dd>${sender}</dd></div><div><dt>Account</dt><dd>${x.customer ? x.customer.name : "Not confirmed"}</dd></div></dl>`;
  };
  const side = (x) => h`<div><span class="eyebrow">${x.id} · ${channelLabels[x.channel] || x.channel}</span>${who(x)}<p dir="auto">${x.text}</p></div>`;
  const canLink = has(d, "link_duplicate");
  const note = canLink ? h`<div class="info-box">Linking retains this source on the original request and prevents a second order.</div>` : dup.link_blocked ? h`<div class="info-box"><strong>These requests cannot be linked.</strong> ${dup.link_blocked}</div>` : "";
  dialog("One request, two channels", h`<p class="modal-intro">A reference already seen on another channel points to ${dup.of}. Compare before linking these conversations.</p><div class="compare-grid">${side(dup.this)}${dup.original ? side(dup.original) : h`<div><span class="eyebrow">${dup.of}</span><p>The original request is no longer available.</p></div>`}</div>${note}`, h`${has(d, "keep_separate") ? h`<button class="btn" data-action="distinct">Keep as a separate order</button>` : h`<button class="btn" data-action="close">Close</button>`}${canLink ? h`<button class="btn dark" data-action="linkduplicate">Link to ${dup.of}</button>` : ""}`);
}

function showHandoff(d) {
  dialog("Create the ERP order", h`<div class="handoff-summary"><span class="record-icon">${icon("box")}</span><div><strong>${d.customer ? d.customer.name : ""}</strong><span>${d.id} · ${d.lines.length} reviewed ${d.lines.length === 1 ? "line" : "lines"}</span></div><strong>${money(d.total)}</strong></div>${d.create_unresolved ? h`<p>The last attempt got no answer from the ERP. The order desk first asks the ERP for this order and creates it only if the ERP shows none, so it is not created twice.</p>` : h`<p>Create the sales order and record its ERP reference. The order number is sent back to the customer on the same thread.</p>`}`, h`<button class="btn" data-action="close">Back to review</button><button class="btn dark" data-action="submit">${d.handoff_label === "Retry handoff" ? "Retry handoff" : "Create order"} ${icon("arrow")}</button>`);
}

function showAddLine(d) {
  const first = st.products[0];
  dialog("Add an order line", h`<form id="addline-form" class="form-grid" data-form="addline"><label>Product<select name="sku" id="addline-sku" required autofocus>${st.products.map((x) => h`<option value="${x.sku}">${x.sku} · ${x.name}</option>`)}</select></label><div class="form-row"><label>Quantity<input type="number" name="qty" min="1" max="${st.app.max_line_qty}" step="1" placeholder="?"></label><label>Selling unit<select name="unit" id="addline-unit">${first ? unitChoices(first) : ""}</select></label></div></form>`, h`<button class="btn" data-action="close">Cancel</button><button class="btn dark" type="submit" form="addline-form">Add line</button>`);
}

function unitChoices(product) {
  return Object.keys(product.units).map((n) => h`<option>${n}</option>`);
}

function showCompose(d, title, intro, text, action, label, tag = "") {
  dialog(title, h`<p class="modal-intro">${intro}</p>${tag}<label class="compose-label">Message<textarea id="compose-text" rows="5" placeholder="Write your reply…" dir="auto" autofocus>${text}</textarea></label>`, h`<button class="btn" data-action="close">Cancel</button><button class="btn dark" data-action="${action}">${label}</button>`);
}

function showAnswered() {
  dialog("Customer answered another way", h`<form id="answered-form" class="form-grid" data-form="answered"><p class="modal-intro">Record how the customer answered (by phone, in person) so the request stops waiting for a reply on the thread. Approve the order again after updating it.</p><label class="compose-label">Note<textarea name="note" rows="3" maxlength="300" required placeholder="For example: called back and confirmed the quantities" dir="auto" autofocus></textarea></label><div id="answered-error" class="form-error" role="alert"></div></form>`, h`<button class="btn" data-action="close">Cancel</button><button class="btn dark" type="submit" form="answered-form">Save note</button>`);
}

function showAbout() {
  dialog("Order desk help", h`<p>Review incoming requests, confirm the customer and check products, selling units and quantities against the original conversation.</p><p>Ask for clarification when information is missing. For shortages, review a compatible alternative and confirm the customer’s approval before proceeding.</p><p>Review all order lines, approve the handoff and create the ERP order. Use Connections to manage channels and Activity to follow the review history.</p>${demo() ? h`<p>Demo mode: drafts are pre-written samples. No AI model is called.</p>` : ""}`, h`${demo() && isAdmin() ? h`<button class="btn" data-action="reset">${icon("refresh")} Reset demo data</button>` : ""}<button class="btn dark" data-action="close">Close</button>`);
}

// ---------------------------------------------------------------- actions

const lineOf = (id) => st.detail && st.detail.lines.find((x) => x.id === id);
const base = () => `/api/requests/${encodeURIComponent(st.selected)}`;

/** Adds the version of the request as the clerk last saw it, so the server refuses the save
 * when a colleague (or the AI draft) changed the request since. Read when the call is made, so
 * a call that waited for the previous action to finish carries the version that action left.
 * After a refusal the page reloads the request and the next action uses its new version. */
function withVersion(body) {
  const d = st.detail;
  if (!d || d.id !== st.selected) return body;
  return { ...(body || {}), expected_version: d.version };
}

async function doAction(path, body, message) {
  const d = await attempt(async () => {
    const result = await post(path, withVersion(body));
    await applyDetail(result);
    return result;
  });
  if (d && message) toast(message);
  render();
  return d;
}

const handlers = {
  async view(el) { await enterView(el.dataset.value); },
  async select(el) { await selectRequest(el.dataset.value); return "skip"; },
  back() { st.mobileDetail = false; },
  async channel(el) { st.channel = el.dataset.value; await loadList(); },
  async clearfilters() { st.search = ""; st.channel = "all"; st.status = "open"; await loadList(); },
  async refresh() { await refreshQuiet(); toast("Inbox refreshed."); return "skip"; },
  async connections() { await showConnections(); return "skip"; },
  async toggleconnection(el) {
    const c = st.connections.find((x) => x.name === el.dataset.value);
    const list = await attempt(() => post(`/api/connections/${el.dataset.value}/${c && c.paused ? "resume" : "pause"}`));
    if (list) { st.connections = list; await loadList(); renderConnections(); }
    render();
    return "skip";
  },
  branding() { showBranding(); return "skip"; },
  async users() { await showUsers(); return "skip"; },
  userpassword(el) {
    const user = st.users.find((x) => String(x.id) === el.dataset.value);
    if (user) showUserPassword(user);
    return "skip";
  },
  async toggleuser(el) {
    const user = st.users.find((x) => String(x.id) === el.dataset.value);
    if (!user) return "skip";
    const done = await attempt(() => post(`/api/users/${user.id}/active`, { active: !user.active }), { reload: false });
    if (done) { await showUsers(); toast(done.active ? "User reactivated." : "User deactivated."); }
    return "skip";
  },
  deleteuser(el) {
    const user = st.users.find((x) => String(x.id) === el.dataset.value);
    if (!user) return "skip";
    st.passwordUser = user.id;
    confirmDialog(`Delete ${user.username}?`, "The account is removed and its sessions end. Past activity keeps the user name.", "Delete user", "deleteuserconfirm");
    return "skip";
  },
  async deleteuserconfirm() {
    const gone = await attempt(() => api("DELETE", `/api/users/${st.passwordUser}`), { reload: false });
    if (gone) { await showUsers(); toast("User deleted."); }
    return "skip";
  },
  async uploadlogo() {
    const input = document.getElementById("logo-file");
    const file = input && input.files[0];
    const err = document.getElementById("brand-error");
    const showError = (message) => { if (err) err.textContent = message; };
    if (!file) { showError("Choose a logo file first."); return "skip"; }
    const brand = await attempt(() => upload("/api/brand/logo", file), { reload: false, onError: showError });
    if (brand) { applyBrand(brand); showBranding(); toast("Logo uploaded."); }
    return "skip";
  },
  resetbrand() { confirmDialog("Reset branding?", "Name, tagline, colours and logo return to the defaults.", "Reset to default", "resetbrandconfirm"); return "skip"; },
  async resetbrandconfirm() {
    const brand = await attempt(() => api("DELETE", "/api/brand"), { reload: false });
    closeDialog();
    if (brand) { applyBrand(brand); toast("Branding reset to default."); }
    return "skip";
  },
  about() { showAbout(); return "skip"; },
  close() { closeDialog(); return "skip"; },
  async logout() {
    try { await post("/logout"); } catch { /* the session may already be gone */ }
    location.href = "/login";
    return "skip";
  },
  reset() { confirmDialog("Reset demo data?", "Restore the starting requests, stock and connections. Current changes will be cleared.", "Reset demo data", "resetconfirm"); return "skip"; },
  async resetconfirm() {
    const list = await attempt(() => post("/api/demo/reset"));
    closeDialog();
    if (list) {
      st.list = list;
      st.detail = null;
      st.selected = list.items[0] ? list.items[0].id : null;
      st.mobileDetail = false;
      if (st.selected) await loadDetail(st.selected);
      toast("Demo data reset.");
    }
  },
  async arrival() {
    const d = await attempt(() => post("/api/demo/arrival"));
    if (d) {
      st.selected = d.id; st.detail = d; st.mobileDetail = true; st.view = "inbox";
      await loadList();
      toast("New message added to the shared inbox.");
    }
  },
  // request actions
  async product(el) { await doAction(`${base()}/lines/${el.dataset.line}/product`, { sku: el.dataset.value }); return "skip"; },
  async confirmunit(el) { await doAction(`${base()}/lines/${el.dataset.line}/confirm-unit`); return "skip"; },
  async confirmqty(el) { await doAction(`${base()}/lines/${el.dataset.line}/confirm-quantity`); return "skip"; },
  async reviewline(el) { await doAction(`${base()}/lines/${el.dataset.line}/review`); return "skip"; },
  async removeline(el) { await doAction(`${base()}/lines/${el.dataset.line}/remove`); return "skip"; },
  async unlinkline(el) { await doAction(`${base()}/lines/${el.dataset.line}/unlink`, undefined, "The line is now ordered on its own. Review it again."); return "skip"; },
  async confirmcustomer(el) { await doAction(`${base()}/customer`, { customer_id: el.dataset.value }, "Customer account confirmed. Prices and stock were read for this customer."); return "skip"; },
  async reviewall() { await doAction(`${base()}/review-all`, undefined, "Lines reviewed. Approve the order to continue."); return "skip"; },
  async redraft() {
    toast(`Re-running the ${draftName()}…`);
    await doAction(`${base()}/redraft`, undefined, `${demo() ? "Sample draft" : "AI draft"} updated. Review the lines.`);
    return "skip";
  },
  async sync() { await doAction(`${base()}/refresh-stock`, undefined, "Stock and prices refreshed. Review the current order lines."); return "skip"; },
  async hold() { await doAction(`${base()}/hold`); return "skip"; },
  async reopen() { await doAction(`${base()}/reopen`); return "skip"; },
  addline() { showAddLine(st.detail); return "skip"; },
  clarify() { showCompose(st.detail, "Clarify the request", `Clarification for ${st.detail.customer ? st.detail.customer.contact || st.detail.customer.name : "this customer"}. Edit it before sending if needed.`, st.detail.suggested_clarification, "sendclarification", "Send clarification", st.detail.clarification_is_ai ? h`<p class="compose-tag">${aiTag(true, "AI-suggested")} ${demo() ? "Built from the sample draft; no model is called." : "Written by the AI draft."} Read it before sending.</p>` : ""); return "skip"; },
  async sendclarification() {
    const text = document.getElementById("compose-text").value.trim();
    closeDialog();
    await doAction(`${base()}/clarification`, text ? { text } : undefined, "Clarification sent. Waiting for the customer’s reply.");
    return "skip";
  },
  compose() { showCompose(st.detail, "Reply to the customer", "Reply through the original channel. Unresolved products stay blocked until confirmed.", "", "sendreply", "Send reply"); return "skip"; },
  async sendreply() {
    const text = document.getElementById("compose-text").value.trim();
    if (!text) { toast("Write a message first."); return "skip"; }
    const d = await doAction(`${base()}/reply`, { text }, "Reply sent.");
    if (d) closeDialog();
    return "skip";
  },
  async checkreply() { await doAction(`/api/demo/requests/${encodeURIComponent(st.selected)}/check-reply`, undefined, "Customer reply received. Check remaining stock and review the lines."); return "skip"; },
  substitute(el) { showSubstitute(st.detail, lineOf(el.dataset.line)); return "skip"; },
  async usesubstitute(el) {
    const d = await doAction(`${base()}/lines/${el.dataset.line}/substitute`, { sku: el.dataset.value, customer_agreed: true }, "Approved substitute added. Review the changed line.");
    if (d) closeDialog();
    return "skip";
  },
  duplicate() { showDuplicate(st.detail); return "skip"; },
  async linkduplicate() {
    const d = await doAction(`${base()}/link-duplicate`, undefined, "Duplicate linked. The original request keeps both channel sources.");
    if (d) closeDialog();
    return "skip";
  },
  async distinct() {
    const d = await doAction(`${base()}/keep-separate`);
    if (d) closeDialog();
    return "skip";
  },
  handoff() { showHandoff(st.detail); return "skip"; },
  async submit() {
    closeDialog();
    const d = await doAction(`${base()}/handoff`);
    if (d && d.erp_order_number) {
      if (d.erp_total_differs) toast(`${d.erp_order_number} created in the ERP, but its total (${money(d.erp_total)}) is not the approved total (${money(d.submitted_total)}). Check it in the ERP.`);
      else toast(d.confirmation === "failed" ? `${d.erp_order_number} created in the ERP. Sending the number to the customer failed.` : `${d.erp_order_number} created in the ERP.`);
    }
    return "skip";
  },
  answered() { showAnswered(); return "skip"; },
  reconcilenone() { confirmDialog("No valid ERP order exists?", "Use this only after checking the ERP: no order for this request is live there (any were cancelled). The request opens again under a new reference and must be reviewed and approved again.", "Reopen the request", "reconcilenoneconfirm"); return "skip"; },
  async reconcilenoneconfirm() {
    closeDialog();
    const d = await doAction(`${base()}/resolve-reconciliation`, { erp_order_number: null }, "Request reopened under a new reference. Review and approve it again.");
    if (d) delete st.drafts[`reconcile:${d.id}`];
    return "skip";
  },
  async retryconfirmation() { await doAction(`${base()}/confirmation/retry`, undefined, "Confirmation sent."); return "skip"; },
  async export() {
    const d = st.detail;
    const blob = await attempt(() => download(`${base()}/export`));
    if (blob) {
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `${d.erp_order_number || d.id}.json`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      toast("Order exported.");
    }
    return "skip";
  },
  async synccatalog() {
    const cat = await attempt(() => post("/api/catalog/sync"));
    if (cat) { st.catalog = cat; st.catalogSearch = ""; st.category = "All"; await loadProducts(); toast("Catalog synced from the ERP."); }
  },
};

const NO_RENDER = new Set(["close", "about", "branding", "reset", "resetbrand", "clarify", "compose", "addline", "substitute", "duplicate", "handoff", "connections", "users", "userpassword", "toggleuser", "deleteuser", "deleteuserconfirm", "logout", "uploadlogo", "select", "export", "answered", "reconcilenone"]);

document.addEventListener("click", async (e) => {
  const el = e.target.closest("[data-action]");
  if (!el || el.disabled) return;
  const handler = handlers[el.dataset.action];
  if (!handler) return;
  try {
    await handler(el);
    if (!NO_RENDER.has(el.dataset.action)) render();
  } catch (err) {
    if (!(err instanceof ApiError)) { console.error(err); toast("Something went wrong."); }
  }
});

// Dialog forms
document.addEventListener("submit", async (e) => {
  const form = e.target;
  if (!(form instanceof HTMLFormElement)) return;
  const kind = form.dataset.form;
  if (!kind) return;
  e.preventDefault();
  if (kind === "brand") {
    const data = new FormData(form);
    const colors = {};
    for (const [key, value] of data.entries()) if (key.startsWith("color:")) colors[key.slice(6)] = value;
    const err = document.getElementById("brand-error");
    err.textContent = "";
    const brand = await attempt(() => post("/api/brand", { name: data.get("name"), tagline: data.get("tagline"), colors }), {
      reload: false,
      onError: (message) => { err.textContent = message; },
    });
    if (brand) { applyBrand(brand); closeDialog(); toast("Branding saved."); }
  } else if (kind === "user") {
    const data = new FormData(form);
    const err = document.getElementById("user-error");
    err.textContent = "";
    const created = await attempt(() => post("/api/users", { username: data.get("username"), password: data.get("password") }), {
      reload: false,
      onError: (message) => { err.textContent = message; },
    });
    if (created) { await showUsers(); toast("User added."); }
  } else if (kind === "userpw") {
    const data = new FormData(form);
    const err = document.getElementById("userpw-error");
    err.textContent = "";
    const done = await attempt(() => post(`/api/users/${st.passwordUser}/password`, { password: data.get("password") }), {
      reload: false,
      onError: (message) => { err.textContent = message; },
    });
    if (done) { await showUsers(); toast("Password reset."); }
  } else if (kind === "answered") {
    const note = String(new FormData(form).get("note") || "").trim();
    const err = document.getElementById("answered-error");
    if (!note) { err.textContent = "Write a short note of the answer."; return; }
    const d = await attempt(async () => {
      const result = await post(`${base()}/answered`, withVersion({ note }));
      await applyDetail(result);
      return result;
    }, { onError: (message) => { err.textContent = message; } });
    if (d) { closeDialog(); toast("Answer recorded. Update the order and approve it again."); }
    render();
  } else if (kind === "reconcile") {
    const number = String(new FormData(form).get("number") || "").trim();
    if (!number) { toast("Enter the ERP order number."); return; }
    const d = await doAction(`${base()}/resolve-reconciliation`, { erp_order_number: number }, `${number} recorded as this request's ERP order. Send the confirmation when ready.`);
    if (d) delete st.drafts[`reconcile:${d.id}`];
  } else if (kind === "addline") {
    const data = new FormData(form);
    const qty = data.get("qty");
    const d = await doAction(`${base()}/lines`, { sku: data.get("sku"), qty: qty === "" ? null : Number(qty), unit: data.get("unit") }, "Line added. Review it before approving.");
    if (d) closeDialog();
  }
});

document.addEventListener("input", (e) => {
  const el = e.target;
  if (el.id === "queue-search") {
    st.search = el.value;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(async () => { try { await loadList(); } catch { /* shown by api */ } render(); }, 250);
  } else if (el.id === "catalog-search") {
    st.catalogSearch = el.value;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(async () => { try { await loadCatalog(); } catch { /* shown by api */ } render(); }, 250);
  } else if (el.id === "note" && st.selected) {
    st.drafts[`note:${st.selected}`] = el.value;
  } else if (el.id === "owner" && st.selected) {
    st.drafts[`owner:${st.selected}`] = el.value;
  } else if (el.id === "reconcile-number" && st.selected) {
    st.drafts[`reconcile:${st.selected}`] = el.value;
  }
});

document.addEventListener("change", async (e) => {
  const el = e.target;
  const d = st.detail;
  try {
    if (el.id === "mobile-view") await enterView(el.value);
    else if (el.id === "status-filter") { st.status = el.value; await loadList(); }
    else if (el.id === "category") { st.category = el.value; await loadCatalog(); }
    else if (el.id === "owner" && d) {
      const r = await doAction(`${base()}/owner`, { owner: el.value.trim() });
      if (r) delete st.drafts[`owner:${d.id}`];
      return;
    } else if (el.id === "note" && d) {
      const r = await doAction(`${base()}/notes`, { notes: el.value });
      if (r) delete st.drafts[`note:${d.id}`];
      return;
    } else if (el.id === "customer" && d) {
      if (!el.value) return;
      await doAction(`${base()}/customer`, { customer_id: el.value }, "Customer account set. Prices and stock were read for this customer.");
      return;
    } else if (el.id === "approve" && d) {
      await doAction(`${base()}/${el.checked ? "approve" : "unapprove"}`);
      return;
    } else if (el.dataset.field === "qty" && d) {
      const raw = el.value.trim();
      await doAction(`${base()}/lines/${el.dataset.line}/quantity`, { qty: raw === "" ? null : Number(raw) });
      return;
    } else if (el.dataset.field === "unit" && d) {
      await doAction(`${base()}/lines/${el.dataset.line}/unit`, { unit: el.value });
      return;
    } else if (el.dataset.field === "pickproduct" && d) {
      if (el.value) await doAction(`${base()}/lines/${el.dataset.line}/product`, { sku: el.value });
      return;
    } else if (el.id === "addline-sku") {
      const product = st.products.find((x) => x.sku === el.value);
      document.getElementById("addline-unit").innerHTML = product ? toText(unitChoices(product)) : "";
      return;
    } else return;
  } catch (err) {
    if (!(err instanceof ApiError)) throw err;
  }
  render();
});

// ---------------------------------------------------------------- polling

// Polls only while drafts are pending and the tab is visible. The delay grows from POLL_MS to
// POLL_MAX_MS while nothing changes and resets on any user action or when the tab returns.
let pollDelay = POLL_MS;
let pollTimer;

function resetPolling() {
  pollDelay = POLL_MS;
  clearTimeout(pollTimer);
  pollTimer = setTimeout(pollOnce, pollDelay);
}

async function pollOnce() {
  let changed = false;
  if (!polling && !document.hidden && !st.busy) {
    const d = st.detail;
    const listPending = st.list.items.some((r) => r.drafting === "pending");
    if ((d && d.drafting === "pending") || listPending) {
      polling = true;
      try {
        const before = JSON.stringify([st.detail, st.list]);
        if (d && d.drafting === "pending") await loadDetail(d.id, { quiet: true });
        await loadList();
        if (JSON.stringify([st.detail, st.list]) !== before) {
          changed = true;
          render();
        }
      } catch {
        /* try again on the next tick */
      } finally {
        polling = false;
      }
    }
  }
  pollDelay = changed ? POLL_MS : Math.min(pollDelay * 1.5, POLL_MAX_MS);
  pollTimer = setTimeout(pollOnce, pollDelay);
}

document.addEventListener("visibilitychange", () => {
  if (!document.hidden) resetPolling();
});
for (const type of ["pointerdown", "keydown"]) document.addEventListener(type, resetPolling, { passive: true });
resetPolling();

// ---------------------------------------------------------------- start

async function start() {
  try {
    const [app, brand] = await Promise.all([get("/api/app"), get("/brand.json")]);
    st.app = app;
    setCurrency(app.currency);
    st.brand = brand;
    document.title = `${brand.name} · Order desk`;
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.content = brand.colors.primary;
    const favicon = document.querySelector('link[rel="icon"]');
    if (favicon) favicon.href = brand.logo_url;
    await loadList();
    if (st.list.items[0]) {
      st.selected = st.list.items[0].id;
      await loadDetail(st.selected);
    }
    render();
    await Promise.all([loadProducts(), loadCustomers()]);
    render();
  } catch (err) {
    if (err instanceof ApiError && err.status === 401) return;
    $app.textContent = "The order desk could not be loaded. Reload the page to try again.";
    console.error(err);
  }
}

start();
