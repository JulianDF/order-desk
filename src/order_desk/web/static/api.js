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
/** The one place a request is made: adds the header and stays on the same origin. Returns the
 * response without interpreting it (the login page uses it directly). */
export async function request(path, options = {}) {
  const headers = { ...CSRF_HEADERS, ...(options.headers || {}) };
  return fetch(path, { credentials: "same-origin", ...options, headers });
}

async function send(path, options) {
  let res;
  try {
    res = await request(path, options);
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
