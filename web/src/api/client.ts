// Typed API client with exact parity to the legacy ui/foundation/api.js
// RFC7807 ProblemDetails handling, plus the session-expired latch.

export interface ProblemEnvelope {
  type?: string;
  title?: string;
  status?: number;
  detail?: unknown;
  instance?: string;
  extensions?: {
    request_id?: string;
    code?: string;
    error?: string;
    field?: string;
    message?: string;
    errors?: Array<{ loc?: unknown[]; msg?: string; type?: string }>;
    [key: string]: unknown;
  };
}

// Strip the leading "body."/"query."/"path." segment Pydantic adds and
// convert the remaining loc into a readable dotted path (parity: ui).
function humanizeFieldPath(loc: unknown): string {
  if (!Array.isArray(loc) || loc.length === 0) return "field";
  const parts = [...loc];
  if (
    parts.length > 1 &&
    (parts[0] === "body" || parts[0] === "query" || parts[0] === "path")
  ) {
    parts.shift();
  }
  return parts.map(String).join(".") || "field";
}

// "Missing or invalid: a, b (max 4)" -- parity: ui _friendlyValidationDetail.
function friendlyValidationDetail(
  fieldErrors: Array<{ loc?: unknown[]; msg?: string }>,
): string {
  const seen = new Set<string>();
  const labels: string[] = [];
  for (const fe of fieldErrors) {
    const path = humanizeFieldPath(fe?.loc);
    if (seen.has(path)) continue;
    seen.add(path);
    labels.push(path);
  }
  const head = labels.slice(0, 4).join(", ");
  const overflow = labels.length > 4 ? ` (+${labels.length - 4} more)` : "";
  return `Missing or invalid: ${head}${overflow}.`;
}

// The machine code of a refusal, from whichever slot the server put it.
function pickCode(slots: Record<string, unknown>): string | null {
  for (const key of ["code", "error"]) {
    const v = slots[key];
    if (typeof v === "string" && v) return v;
  }
  return null;
}

/** The problem type of a workspace whose remote machine is offline (503). */
export const MACHINE_OFFLINE = "/errors/machine-offline";

export class ApiError extends Error {
  override name = "ApiError";
  status: number;
  type: string;
  title: string;
  detail: string | null;
  requestId: string | null;
  fieldErrors: Record<string, string>;
  code: string | null;
  raw: ProblemEnvelope;

  constructor(envelope: ProblemEnvelope) {
    super(envelope.title || `HTTP ${envelope.status ?? 0}`);
    const ext = envelope.extensions ?? {};
    this.status = envelope.status ?? 0;
    this.type = envelope.type ?? "about:blank";
    this.requestId = ext.request_id ?? null;
    this.code = pickCode(ext);
    this.raw = envelope;

    // Field-shaped validation errors (FastAPI RequestValidationError) get
    // the friendly treatment; a domain refusal keeps the server's own
    // detail. Branch on the SHAPE of the payload, not the status.
    const rawErrors = Array.isArray(ext.errors) ? ext.errors : null;
    if (rawErrors && rawErrors.length > 0) {
      this.fieldErrors = {};
      for (const fe of rawErrors) {
        const path = humanizeFieldPath(fe?.loc);
        this.fieldErrors[path] = typeof fe?.msg === "string" ? fe.msg : "";
      }
      this.title = "Data is incomplete";
      this.detail = friendlyValidationDetail(rawErrors);
    } else {
      this.fieldErrors = {};
      this.title = envelope.title ?? "";
      this.detail =
        typeof envelope.detail === "string" ? envelope.detail : null;
    }
  }
}

// ---- the ONE reader for a refused write (parity: ui readRefusal) ----

const SNAKE_CODE = /^[a-z][a-z0-9]*(_[a-z0-9]+)+$/;

const BARE_SENTENCES: Record<string, string> = {
  auth_required: "Your session has ended; sign in again.",
  forbidden_role: "Your role does not allow this.",
  access_denied: "You don't have enough access for this.",
};

const IN_USE_BY =
  /^in_use_by:\s*\d+\s+(\w[\w ]*(?: \([\w ]+\))?)\(s\)\s+reference\s+(['"])((?:(?!\2).)+)\2\s+\(first:\s*(['"])((?:(?!\4).)+)\4\)\s*$/;
const ALREADY_EXISTS =
  /^(\w[\w ]*?) with (.+?) already exists \(id=(['"])((?:(?!\3).)+)\3\)\s*$/;
const ASSIGNMENT = /(\w+)=(['"])(.*?)\2/g;

const PLAIN_MAX = 500;

function article(word: string): string {
  return /^[aeiou]/i.test(word) ? "an" : "a";
}

// A kind is a Python identifier on the server: said as words.
function words(kind: string): string {
  return kind.replace(/_/g, " ");
}

function plainSentence(sentence: string): string {
  if (sentence.length > PLAIN_MAX) return sentence;
  const block = sentence.startsWith("in_use_by:")
    ? IN_USE_BY.exec(sentence)
    : null;
  if (block) {
    const kind = words(block[1] as string);
    const q1 = block[2] as string;
    const quoted = block[3] as string;
    const first = block[5] as string;
    return `${q1}${quoted}${q1} is still in use by ${article(kind)} ${kind}, for example ${first}. Remove or change that first.`;
  }
  if (/^in_use_by:\s*\S/.test(sentence)) {
    const rest = sentence.replace(/^in_use_by:\s*/, "").trim();
    return rest.charAt(0).toUpperCase() + rest.slice(1);
  }
  const dup = sentence.includes(" already exists (id=")
    ? ALREADY_EXISTS.exec(sentence)
    : null;
  if (dup) {
    const pairs: Array<[string, string, string]> = [];
    for (const m of (dup[2] as string).matchAll(ASSIGNMENT)) {
      pairs.push([m[0], m[1] as string, m[3] as string]);
    }
    if (pairs.length > 0 && pairs.map((p) => p[0]).join(", ") === dup[2]) {
      const spoken = words(dup[1] as string);
      const kind = spoken.charAt(0).toLowerCase() + spoken.slice(1);
      return `${article(kind).replace(/^a/, "A")} ${kind} with ${pairs.map((p) => `${p[1]} ${p[2]}`).join(" and ")} already exists: ${dup[4]}.`;
    }
  }
  return sentence;
}

// Whether a request-validation entry points at a FIELD a person can name
// (a string segment after the body/query/path prefix; parity: ui).
function namesAField(entry: { loc?: unknown[] } | null): boolean {
  const loc = entry?.loc;
  if (!Array.isArray(loc) || loc.length === 0) return false;
  const prefixed = loc[0] === "body" || loc[0] === "query" || loc[0] === "path";
  return (prefixed ? loc.slice(1) : loc).some(
    (segment) => typeof segment === "string",
  );
}

export interface Refusal {
  code: string | null;
  field: string | null;
  sentence: string;
  message: string;
  requestId: string | null;
}

export function readRefusal(err: unknown, fallback?: string): Refusal {
  const apiErr = err instanceof ApiError ? err : null;
  const env = apiErr?.raw;
  const ext = (env?.extensions ?? {}) as Record<string, unknown>;
  const det =
    env && typeof env.detail === "object" && env.detail !== null
      ? (env.detail as Record<string, unknown>)
      : {};
  const rawErrors =
    Array.isArray(ext.errors) && ext.errors.length > 0
      ? (ext.errors as Array<{ loc?: unknown[]; msg?: string }>)
      : null;
  const firstEntry = rawErrors?.[0];
  const first =
    firstEntry && typeof firstEntry === "object" ? firstEntry : null;
  const text = typeof apiErr?.detail === "string" ? apiErr.detail.trim() : "";

  let code: string | null = pickCode(ext);
  if (!code) {
    if (/^in_use_by:/.test(text)) code = "in_use_by";
    else if (SNAKE_CODE.test(text)) code = text;
  }
  if (code == null) {
    const detCode = pickCode(det);
    if (detCode) code = detCode;
  }

  let field: string | null = null;
  if (typeof ext.field === "string") field = ext.field;
  else if (first && Array.isArray(first.loc) && first.loc.length > 0) {
    field = humanizeFieldPath(first.loc);
  }

  let sentence = "";
  if (rawErrors) {
    if (
      rawErrors.length === 1 &&
      first &&
      typeof first.msg === "string" &&
      first.msg.trim()
    ) {
      sentence = first.msg;
    }
  } else {
    const candidates = [ext.message, det.message, apiErr?.detail];
    for (const m of candidates) {
      if (typeof m === "string" && m.trim() && m.trim() !== code) {
        sentence = m;
        break;
      }
    }
  }

  let message: string;
  if (sentence) {
    message =
      rawErrors && namesAField(first)
        ? `${field}: ${plainSentence(sentence)}`
        : plainSentence(sentence);
  } else if (code && BARE_SENTENCES[code]) {
    message = BARE_SENTENCES[code] as string;
  } else if (rawErrors && text) {
    message = text;
  } else {
    const base =
      (apiErr && (apiErr.title || apiErr.message)) ||
      fallback ||
      "Request failed";
    message = code ? `${base} (${code})` : base;
  }

  return {
    code,
    field,
    sentence,
    message,
    requestId: apiErr?.requestId ?? null,
  };
}

// ---- apiFetch ----

const T0103A_DETAIL = /pg_type_typname_nsp_index|relation .* does not exist/i;

// Session-expired latch: a 401 from any route but /auth/* may mean the
// session ended. One shared probe decides; only an unauthenticated answer
// latches (parity: ui noticeUnauthorized).
export let sessionExpired = false;
let probing = false;

export function resolvePath(path: string): string {
  if (typeof path !== "string" || path.length === 0) {
    throw new TypeError("apiFetch: path must be a non-empty string");
  }
  if (
    path.startsWith("/v1/") ||
    path.startsWith("/console/") ||
    path.startsWith("/canvas/")
  ) {
    return path;
  }
  if (path.startsWith("/")) return `/v1${path}`;
  return `/v1/${path}`;
}

function isT0103aRetryable(envelope: ProblemEnvelope | null): boolean {
  return Boolean(
    envelope &&
      envelope.status === 502 &&
      envelope.type === "/errors/provider-error" &&
      typeof envelope.detail === "string" &&
      T0103A_DETAIL.test(envelope.detail),
  );
}

async function parseEnvelope(res: Response): Promise<ProblemEnvelope> {
  let body: unknown = null;
  try {
    body = await res.json();
  } catch {
    body = null;
  }
  if (body && typeof body === "object") {
    const env = body as ProblemEnvelope;
    if (typeof env.status !== "number") env.status = res.status;
    return env;
  }
  return {
    type: "about:blank",
    title: res.statusText || `HTTP ${res.status}`,
    status: res.status,
    detail: null,
  };
}

interface SingleResult {
  ok: boolean;
  data: unknown;
  envelope: ProblemEnvelope | null;
}

async function singleFetch(
  method: string,
  url: string,
  body: unknown,
  opts: { signal?: AbortSignal; headers?: Record<string, string> },
): Promise<SingleResult> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    ...opts.headers,
  };
  const init: RequestInit = {
    method,
    headers,
    credentials: "same-origin",
  };
  if (body !== undefined && body !== null) {
    if (typeof FormData !== "undefined" && body instanceof FormData) {
      // FormData uploads: let fetch synthesise the Content-Type header
      // itself (it carries the multipart boundary the server needs).
      init.body = body;
    } else {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
  }
  if (opts.signal) init.signal = opts.signal;

  let res: Response;
  try {
    res = await fetch(url, init);
  } catch (e) {
    throw new ApiError({
      type: "/errors/network-error",
      title: "Network error",
      detail: e instanceof Error ? e.message : String(e),
      status: 0,
    });
  }

  if (res.status === 204) return { ok: true, data: undefined, envelope: null };

  if (!res.ok) {
    const envelope = await parseEnvelope(res);
    return { ok: false, data: null, envelope };
  }

  let data: unknown = null;
  try {
    data = await res.json();
  } catch {
    data = null;
  }
  return { ok: true, data, envelope: null };
}

function noticeUnauthorized(url: string): void {
  if (probing || sessionExpired || url.startsWith("/v1/auth/")) return;
  probing = true;
  singleFetch("GET", "/v1/auth/status", null, {})
    .then(
      (r) => {
        const data = r.data as { authenticated?: boolean } | null;
        if (r.ok && data && data.authenticated === false) {
          sessionExpired = true;
          window.dispatchEvent(new CustomEvent("primer:session-expired"));
        }
      },
      () => undefined,
    )
    .then(() => {
      probing = false;
    });
}

export async function apiFetch<T>(
  method: string,
  path: string,
  body?: unknown,
  opts: { signal?: AbortSignal; headers?: Record<string, string> } = {},
): Promise<T> {
  const upper = String(method || "GET").toUpperCase();
  const url = resolvePath(path);

  let result = await singleFetch(upper, url, body, opts);
  // The single T0103a retry: one 502 provider-error matching the pg_type
  // / missing-relation signature is retried exactly once.
  if (!result.ok && isT0103aRetryable(result.envelope)) {
    result = await singleFetch(upper, url, body, opts);
  }

  if (!result.ok) {
    if (result.envelope && result.envelope.status === 401) {
      noticeUnauthorized(url);
    }
    throw new ApiError(result.envelope as ProblemEnvelope);
  }
  return result.data as T;
}

export function apiGet<T>(
  path: string,
  opts?: { signal?: AbortSignal },
): Promise<T> {
  return apiFetch<T>("GET", path, undefined, opts);
}
export function apiPost<T>(
  path: string,
  body?: unknown,
  opts?: { signal?: AbortSignal },
): Promise<T> {
  return apiFetch<T>("POST", path, body, opts);
}
export function apiPut<T>(
  path: string,
  body?: unknown,
  opts?: { signal?: AbortSignal },
): Promise<T> {
  return apiFetch<T>("PUT", path, body, opts);
}
export function apiPatch<T>(
  path: string,
  body?: unknown,
  opts?: { signal?: AbortSignal },
): Promise<T> {
  return apiFetch<T>("PATCH", path, body, opts);
}
export function apiDelete<T>(
  path: string,
  opts?: { signal?: AbortSignal },
): Promise<T> {
  return apiFetch<T>("DELETE", path, undefined, opts);
}

/**
 * Send a file as the body of a PUT, and say how much of it is sent (0 to 1).
 * XMLHttpRequest, because fetch does not report the progress of an upload.
 */
export function apiUpload<T>(
  path: string,
  file: Blob,
  opts: { signal?: AbortSignal; onProgress?: (sent: number) => void } = {},
): Promise<T> {
  const url = resolvePath(path);
  return new Promise<T>((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("PUT", url);
    xhr.setRequestHeader("Accept", "application/json");
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable && e.total > 0) {
        opts.onProgress?.(e.loaded / e.total);
      }
    };
    xhr.onload = () => {
      const res = new Response(xhr.responseText, {
        status: xhr.status,
        statusText: xhr.statusText,
      });
      if (res.ok) {
        resolve(res.json() as Promise<T>);
        return;
      }
      // Signed out, a large body is refused for its size before anybody asks who sent it.
      if (res.status === 401 || res.status === 413) noticeUnauthorized(url);
      parseEnvelope(res).then((env) => reject(new ApiError(env)), reject);
    };
    xhr.onerror = () =>
      reject(
        new ApiError({
          type: "/errors/network-error",
          title: "Network error",
          detail: "The connection broke before the file was sent.",
          status: 0,
        }),
      );
    xhr.onabort = () =>
      reject(new DOMException("The upload was cancelled.", "AbortError"));
    opts.signal?.addEventListener("abort", () => xhr.abort(), { once: true });
    xhr.send(file);
  });
}

export interface ConsoleConfig {
  docs_url: string;
  version: string;
  /** Where the frame of a live block is, when the server has one. */
  live_frame?: string;
}

export function fetchConsoleConfig(): Promise<ConsoleConfig> {
  return apiFetch<ConsoleConfig>("GET", "/console/config.json");
}
