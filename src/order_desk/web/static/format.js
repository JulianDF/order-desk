import { h, trusted } from "./html.js";

const PATHS = {
  inbox: "M4 4h16v11h-5l-2 3h-2l-2-3H4z",
  catalog: "M4 4h6v6H4zm10 0h6v6h-6zM4 14h6v6H4zm10 0h6v6h-6z",
  activity: "M4 12h4l3-8 4 16 3-8h3",
  submitted: "m5 12 4 4L19 6",
  search: "m20 20-5-5M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0",
  arrow: "m9 5 7 7-7 7",
  back: "m15 5-7 7 7 7",
  plus: "M12 5v14M5 12h14",
  check: "m5 12 4 4L19 6",
  close: "m6 6 12 12M6 18 18 6",
  refresh: "M20 7v5h-5M4 17v-5h5M6 7a7 7 0 0 1 12-1l2 3M4 15l2 3a7 7 0 0 0 12-1",
  link: "m9 15 6-6M8 16l-1 1a4 4 0 0 1-5-5l4-4a4 4 0 0 1 5 0m2 0 1-1a4 4 0 0 1 5 5l-4 4a4 4 0 0 1-5 0",
  box: "m3 7 9-4 9 4-9 4zM3 7v10l9 4 9-4V7M12 11v10",
  settings: "M4 7h16M4 17h16M8 4v6M16 14v6",
  email: "M3 5h18v14H3zM3 5l9 8 9-8",
  web: "M3 4h18v16H3zM3 9h18M7 6h.1M10 6h.1",
  whatsapp: "M20 11a8 8 0 0 1-12 7l-5 2 1-5A8 8 0 1 1 20 11zM8 8c0 4 4 6 7 6",
  alert: "M12 3 2 21h20zM12 9v5M12 17h.1",
  clock: "M12 8v5l3 2M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0",
  download: "M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5",
  note: "M5 3h14v18H5zM8 8h8M8 12h8M8 16h5",
  palette: "M12 3a9 9 0 1 0 0 18c1.5 0 2-1 1.5-2s0-2 1.5-2h2a4 4 0 0 0 4-4c0-5-4-10-9-10zM7.5 11h.1M10 7.5h.1M14.5 7.5h.1",
  logout: "M10 4H5v16h5M15 8l4 4-4 4M19 12H9",
  users: "M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM2 21v-1a6 6 0 0 1 6-6h2a6 6 0 0 1 6 6v1M17 4a4 4 0 0 1 0 7M22 21v-1a6 6 0 0 0-4-5.6",
  trash: "M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13",
};

export function icon(name, cls = "") {
  return trusted(
    `<svg class="icon ${cls}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${PATHS[name] || PATHS.box}"/></svg>`,
  );
}

/** Adds thousands separators to a decimal string without touching its digits. */
export function group(text) {
  const s = String(text);
  const m = /^(-?)(\d+)(\.\d+)?$/.exec(s);
  if (!m) return s;
  return m[1] + m[2].replace(/\B(?=(\d{3})+(?!\d))/g, ",") + (m[3] || "");
}

let currency = "";
let formatter = null;

/** Sets the ISO 4217 code shown with amounts; empty shows plain numbers. */
export function setCurrency(code) {
  currency = code || "";
  formatter = null;
}

export const currencyCode = () => currency;

/** Formats a decimal string, keeping its number of decimals. */
function amount(v) {
  const s = String(v);
  const m = /^-?\d+(?:\.(\d+))?$/.exec(s);
  if (!currency || !m) return group(s);
  const digits = m[1] ? m[1].length : 0;
  try {
    formatter = formatter && formatter.digits === digits ? formatter : null;
    if (!formatter) {
      const f = new Intl.NumberFormat("en-US", {
        style: "currency", currency, minimumFractionDigits: digits, maximumFractionDigits: digits,
      });
      formatter = { digits, format: (x) => f.format(x) };
    }
    return formatter.format(Number(s));
  } catch {
    return group(s);
  }
}

export const money = (v) => (v === null || v === undefined ? "No price" : amount(v));
export const num = (v) => (v === null || v === undefined ? "" : Number(v).toLocaleString("en-US"));

const sameDay = (a, b) => a.toDateString() === b.toDateString();

export function clock(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  const time = d.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
  if (sameDay(d, new Date())) return time;
  return `${d.toLocaleDateString("en-GB", { day: "numeric", month: "short" })} ${time}`;
}

export function dateLabel(date = new Date()) {
  return date
    .toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short" })
    .replace(",", "")
    .toUpperCase();
}

export function initials(name) {
  return (
    String(name || "")
      .split(/\s+/)
      .filter(Boolean)
      .slice(0, 2)
      .map((w) => w[0])
      .join("")
      .toUpperCase() || "?"
  );
}

export const titleCase = (key) => {
  const words = String(key).replace(/[_-]/g, " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
};

/** The name of the base unit (the unit worth 1), for "pieces"-style labels. */
export function baseUnitName(units, fallback = "units") {
  const list = Array.isArray(units) ? units : Object.entries(units || {}).map(([name, base_units]) => ({ name, base_units }));
  const base = list.find((u) => Number(u.base_units) === 1);
  return base ? `${base.name}s`.replace(/ss$/, "s") : fallback;
}

export function unitSummary(units) {
  const entries = Array.isArray(units) ? units.map((u) => [u.name, u.base_units]) : Object.entries(units || {});
  return entries
    .filter(([, base]) => Number(base) > 1)
    .map(([name, base]) => `${num(base)} per ${name}`)
    .join(", ");
}

export function pill(badge, status) {
  const tone = badge.tone || "neutral";
  let mark = "";
  if (status === "submitted") mark = icon("check");
  else if ((status === "open" && tone === "amber") || tone === "red") mark = icon("alert");
  return h`<span class="pill ${tone}">${mark}${mark ? " " : ""}${badge.text}</span>`;
}
