export class ApiError extends Error {
  constructor(status, detail) {
    super(detail);
    this.status = status;
  }
}

function detailText(data, status) {
  const detail = data && data.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) return detail.map((d) => d.msg || "Invalid input").join("; ");
  return `The request failed (${status}).`;
}

// Every state-changing request carries this header; the server refuses it without.
// It cannot be sent from another site without a CORS preflight, which the server never grants.
const CSRF_HEADERS = { "X-Requested-With": "order-desk" };
const SAFE_METHODS = ["GET", "HEAD", "OPTIONS"];

// Safety net: any same-origin fetch that changes state gets the header, even one made directly.
const nativeFetch = window.fetch.bind(window);
window.fetch = (input, init = {}) => {
  const method = String(init.method || (input && input.method) || "GET").toUpperCase();
  if (SAFE_METHODS.includes(method)) return nativeFetch(input, init);
  const headers = new Headers(init.headers || (input instanceof Request ? input.headers : undefined));
  if (!headers.has("X-Requested-With")) headers.set("X-Requested-With", CSRF_HEADERS["X-Requested-With"]);
  return nativeFetch(input, { ...init, headers });
};

async function send(path, options) {
  let res;
  try {
    const headers = { ...CSRF_HEADERS, ...(options.headers || {}) };
    res = await fetch(path, { credentials: "same-origin", ...options, headers });
  } catch {
    throw new ApiError(0, "Could not reach the server.");
  }
  if (res.status === 401) {
    location.href = "/login";
    throw new ApiError(401, "Not authenticated");
  }
  return res;
}

async function parse(res) {
  let data = null;
  try {
    data = await res.json();
  } catch {
    /* an empty or non-JSON body */
  }
  if (!res.ok) throw new ApiError(res.status, detailText(data, res.status));
  return data;
}

export async function api(method, path, body) {
  const options = { method, headers: {} };
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  return parse(await send(path, options));
}

export const get = (path) => api("GET", path);
export const post = (path, body) => api("POST", path, body);

export async function upload(path, file) {
  const form = new FormData();
  form.append("file", file);
  return parse(await send(path, { method: "POST", body: form }));
}

export async function download(path) {
  const res = await send(path, { method: "GET" });
  if (!res.ok) await parse(res);
  return res.blob();
}
