// Talks to the gateway. The access token lives only in this module's memory (never in localStorage or
// sessionStorage); the refresh token is an httpOnly cookie the browser sends to /api/auth/* by itself.

const REFRESH_PATH = "/api/auth/refresh";
const REFRESH_MARGIN_S = 60; // refresh this long before the access token expires
const MIN_REFRESH_DELAY_S = 5;
const REFRESH_LOCK = "docmind-refresh";
// a 401 from these means "wrong credentials" or "no session", never "the access token expired"
const NO_REFRESH_PATHS = new Set(["/api/auth/login", "/api/auth/register", REFRESH_PATH, "/api/auth/logout"]);
const FALLBACK_MESSAGES = {
  0: "Can't reach DocMind. Check your connection and try again.",
  401: "Please log in again.",
  403: "You don't have permission to do that.",
  404: "Not found.",
  413: "The file is too large.",
  429: "Too many requests. Try again in a moment.",
  502: "The language model failed. Try again.",
  503: "A DocMind service is unavailable. Try again shortly.",
};

let accessToken = null;
let refreshTimer = null;
let refreshPromise = null;

/** An HTTP error from the gateway; `message` is ready to show to the user. */
export class ApiError extends Error {
  constructor(status, message, { detail = null, retryAfter = null, cause } = {}) {
    super(message, cause ? { cause } : undefined);
    this.name = "ApiError";
    this.status = status; // 0 = the request never got a response
    this.detail = detail; // the raw `detail` from the JSON error body
    this.retryAfter = retryAfter; // seconds, from a 429's Retry-After header
  }

  static async fromResponse(resp) {
    let detail = null;
    try {
      detail = (await resp.json())?.detail ?? null;
    } catch {
      // not a JSON body
    }
    const retryAfter = Number.parseInt(resp.headers.get("Retry-After") ?? "", 10);
    return new ApiError(resp.status, describeError(resp.status, detail), {
      detail,
      retryAfter: retryAfter > 0 ? retryAfter : null,
    });
  }
}

// FastAPI errors: {"detail": "message"} or, for validation, {"detail": [{loc, msg, ...}, ...]}
function describeError(status, detail) {
  if (typeof detail === "string" && detail.trim()) return detail;
  if (Array.isArray(detail) && detail.length) {
    return detail
      .map((item) => {
        const field = (item?.loc ?? []).filter((part) => part !== "body" && typeof part === "string").join(".");
        const msg = item?.msg ?? "invalid value";
        return field ? `${field}: ${msg}` : msg;
      })
      .join("; ");
  }
  return FALLBACK_MESSAGES[status] ?? `Request failed (HTTP ${status}).`;
}

function networkError(cause) {
  return new ApiError(0, FALLBACK_MESSAGES[0], { cause });
}

const isAbort = (err) => err?.name === "AbortError";

// ---------- the access token ----------

/** Keep a new access token in memory and schedule its refresh 60 s before it expires (null clears it). */
export function setAccessToken(t, expiresIn) {
  accessToken = t || null;
  clearTimeout(refreshTimer);
  refreshTimer = null;
  const lifetimeS = Number(expiresIn);
  if (accessToken && lifetimeS > 0) {
    const delayS = Math.max(lifetimeS - REFRESH_MARGIN_S, MIN_REFRESH_DELAY_S);
    refreshTimer = setTimeout(refreshInBackground, delayS * 1000);
  }
}

/** The current access token, or null when logged out. */
export function getAccessToken() {
  return accessToken;
}

function refreshInBackground() {
  refreshAccessToken().catch((err) => {
    // 401: the session is gone (logged out in another tab, revoked, expired). Anything else (offline,
    // a service restarting) is retried by the next request that gets a 401.
    if (err instanceof ApiError && err.status === 401) notifyLogout();
  });
}

function notifyLogout() {
  setAccessToken(null);
  window.dispatchEvent(new CustomEvent("auth:logout"));
}

/**
 * Trade the refresh cookie for a new access token (the cookie is rotated). Concurrent callers share one
 * request. Resolves to {access_token, token_type, expires_in}; rejects with ApiError (401 = no session).
 */
export function refreshAccessToken() {
  if (!refreshPromise) {
    refreshPromise = withRefreshLock(requestNewToken).finally(() => {
      refreshPromise = null;
    });
  }
  return refreshPromise;
}

// All tabs share one refresh cookie, and auth treats a rotated-away token as stolen (reuse detection
// revokes the whole family). Taking a cross-tab lock makes each refresh send the cookie the previous
// one set. (navigator.locks needs a secure context: https, localhost or 127.0.0.1.)
function withRefreshLock(fn) {
  return navigator.locks?.request ? navigator.locks.request(REFRESH_LOCK, fn) : fn();
}

async function requestNewToken() {
  let resp;
  try {
    resp = await fetch(REFRESH_PATH, { method: "POST", credentials: "same-origin", cache: "no-store" });
  } catch (err) {
    throw networkError(err);
  }
  if (!resp.ok) {
    const err = await ApiError.fromResponse(resp);
    if (err.status === 401) setAccessToken(null);
    throw err;
  }
  const data = await resp.json();
  setAccessToken(data.access_token, data.expires_in);
  return data;
}

// ---------- requests ----------

function isPlainObject(value) {
  if (value === null || typeof value !== "object") return false;
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null || Array.isArray(value);
}

async function send(path, init) {
  const headers = new Headers(init.headers);
  let body = init.body;
  if (isPlainObject(body)) {
    body = JSON.stringify(body);
    if (!headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  }
  if (accessToken && !headers.has("Authorization")) headers.set("Authorization", `Bearer ${accessToken}`);
  try {
    return await fetch(path, { credentials: "same-origin", ...init, headers, body });
  } catch (err) {
    if (isAbort(err)) throw err;
    throw networkError(err);
  }
}

/**
 * fetch() with the Bearer token. A plain-object `body` is sent as JSON. On a 401 the token is refreshed
 * once (one request shared by all callers) and the request retried; if the refresh fails, `auth:logout`
 * is dispatched on window. Resolves to the Response; rejects with ApiError for any non-2xx status
 * (an AbortError from `opts.signal` is passed through). `opts.retry = false` skips the refresh.
 */
export async function apiFetch(path, opts = {}) {
  const { retry = true, ...init } = opts;
  let resp = await send(path, init);
  const pathname = new URL(path, window.location.origin).pathname;
  if (resp.status === 401 && retry && !NO_REFRESH_PATHS.has(pathname)) {
    try {
      await refreshAccessToken();
    } catch (err) {
      notifyLogout();
      throw new ApiError(401, "Your session has ended. Please log in again.", { cause: err });
    }
    resp = await send(path, init);
  }
  if (!resp.ok) throw await ApiError.fromResponse(resp);
  return resp;
}

/** apiFetch, then the parsed JSON body (null for 204 No Content or an empty body). */
export async function apiJson(path, opts = {}) {
  const headers = new Headers(opts.headers);
  if (!headers.has("Accept")) headers.set("Accept", "application/json");
  const resp = await apiFetch(path, { ...opts, headers });
  if (resp.status === 204) return null;
  const text = await resp.text();
  if (!text) return null;
  try {
    return JSON.parse(text);
  } catch (err) {
    throw new ApiError(resp.status, "The server sent a response DocMind couldn't read.", { cause: err });
  }
}

// ---------- the chat stream (Server-Sent Events over a POST) ----------

/**
 * Parse one SSE block ("event: token\ndata: {...}") into {event, data}; data is parsed as JSON when it
 * can be. Returns null for a block without data (a comment or keep-alive).
 */
export function parseSSEBlock(raw) {
  let event = "message";
  const data = [];
  for (const line of String(raw ?? "").split(/\r\n|\r|\n/)) {
    if (!line || line.startsWith(":")) continue;
    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? "" : line.slice(colon + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "event") event = value || "message";
    else if (field === "data") data.push(value);
  }
  if (!data.length) return null;
  const text = data.join("\n");
  try {
    return { event, data: JSON.parse(text) };
  } catch {
    return { event, data: text };
  }
}

/**
 * POST a ChatRequest to /api/chat and call onEvent({event, data}) for every event as it arrives
 * (status, sources, token, done, error; see PROJECT_SPEC.md §7.3). Resolves when the stream ends.
 * Aborting `signal` stops the request (rejects with an AbortError) and the gateway stops generating.
 */
export async function streamChat(body, onEvent, signal) {
  const resp = await apiFetch("/api/chat", {
    method: "POST",
    body,
    signal,
    headers: { Accept: "text/event-stream" },
  });
  const reader = resp.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  let finished = false;
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer = (buffer + value).replace(/\r\n/g, "\n");
      let end = buffer.indexOf("\n\n");
      while (end !== -1) {
        const evt = parseSSEBlock(buffer.slice(0, end));
        buffer = buffer.slice(end + 2);
        if (evt) onEvent(evt);
        end = buffer.indexOf("\n\n");
      }
    }
    finished = true;
    const last = parseSSEBlock(buffer); // a final block that wasn't followed by a blank line
    if (last) onEvent(last);
  } finally {
    if (!finished) reader.cancel().catch(() => {}); // onEvent threw or the read failed: drop the connection
  }
}
