// The one escape helper. Every value interpolated into markup goes through `h`,
// which escapes it unless it is itself the result of `h` (or a list of those).
// API and user text is never concatenated into HTML any other way.

class Safe {
  constructor(text) {
    this.text = text;
  }
  toString() {
    return this.text;
  }
}

const ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;", "`": "&#96;" };

export function esc(value) {
  return String(value ?? "").replace(/[&<>"'`]/g, (c) => ESCAPES[c]);
}

function part(value) {
  if (value instanceof Safe) return value.text;
  if (Array.isArray(value)) return value.map(part).join("");
  if (value === false || value === null || value === undefined) return "";
  return esc(value);
}

export function h(strings, ...values) {
  let out = strings[0];
  values.forEach((value, i) => {
    out += part(value) + strings[i + 1];
  });
  return new Safe(out);
}

/** Markup that is a fixed string written in this code base, never data. */
export function trusted(text) {
  return new Safe(text);
}

export function toText(value) {
  return part(value);
}
