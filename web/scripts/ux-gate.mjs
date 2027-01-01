#!/usr/bin/env node
// The UX / perf / a11y quality gate.
//
// Two parts:
//  1. A bundle-budget gate that reads web/dist (cold-boot JS/CSS gzipped
//     sizes plus a lazy-only guard on index.html).
//  2. A real-browser matrix over headless Chromium (playwright-core):
//     every (viewport, theme, route) combination is checked for page
//     errors, console errors (including CSP violations), failed or >= 400
//     requests, horizontal overflow, CLS, mobile touch targets and input
//     font sizes, axe-core WCAG 2.x AA violations, and a dark first-paint
//     ground check (the document root and body never compute to pure white
//     on the dark theme). Two interaction checks ride the same server:
//     Select-above-Sheet, and a prefers-reduced-motion check on the
//     platform providers route (content stays visible, animations stand
//     down).
//
// Usage: node scripts/ux-gate.mjs [--url <live-base-url>]
// With --url the gate runs against a live server instead of starting its
// own mock server (the bundle budget gate is skipped: it reads dist).

import { createServer } from "node:http";
import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { homedir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { gzipSync } from "node:zlib";
import { chromium } from "playwright-core";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const DIST = path.join(ROOT, "dist");

// ---- the hard limits --------------------------------------------------------

const JS_BUDGET_KIB = 140; // warn above this
const JS_FAIL_KIB = 145; // fail above this
const CSS_BUDGET_KIB = 25; // fail above this

// The EXACT policy the primer API serves for /console (copied from
// primer/api/_app_middleware.py _CONSOLE_CSP).
const CONSOLE_CSP = [
  "default-src 'none';",
  "script-src 'self';",
  "style-src 'self' 'unsafe-inline';",
  "font-src 'self';",
  "img-src 'self' data: blob:;",
  "media-src 'self' blob:;",
  "connect-src 'self' ws: wss:;",
  "frame-src 'self';",
  "frame-ancestors 'self';",
  "worker-src 'self' blob:;",
  "base-uri 'none';",
  "form-action 'self'",
].join(" ");

const VIEWPORTS = [
  { width: 1440, height: 900, name: "1440x900" },
  { width: 1024, height: 768, name: "1024x768" },
  { width: 390, height: 844, name: "390x844" },
  { width: 320, height: 568, name: "320x568" },
];
const THEMES = ["dark", "light"];
const ROUTES = [
  { path: "/console/studio/w/ws-1/s/sess-1", ready: '[data-testid="session-header"]', name: "studio session", composerInView: true },
  { path: "/console/platform/providers", ready: '[role="tablist"]', name: "platform providers" },
  { path: "/console/platform/agents", ready: 'h1:has-text("Agents")', name: "platform agents" },
  { path: "/console/system/dashboard", ready: 'h1:has-text("Dashboard")', name: "system dashboard" },
];

// ---- the mocked API (authenticated admin, realistic data) --------------------

const ISO = "2026-06-01T12:00:00Z";

const AUTH_STATUS = {
  has_user: true,
  authenticated: true,
  username: "admin",
  role: "admin",
  principal: { type: "user", id: "u-admin", display: "admin", role: "admin", source: "local" },
  must_change_password: false,
  default_workspace_id: "ws-1",
  setup_complete: true,
  setup_missing: [],
  sign_in_method: "password",
};

const PROTECTION = {
  stored_secrets: { encrypted: true, source: "variable", path: null, old_key_can_go: true },
  links: [
    { name: "database", kind: "postgres", encrypted: true, verified: true },
    { name: "semantic-search-of-the-second-region", kind: "postgres", encrypted: null, verified: false },
    { name: "remote-docker", kind: "docker", encrypted: false, verified: false },
  ],
};

const ACCESS = { owners: ["u-admin"], grants: {}, public: false, public_tools: [], members: [], rev: 1 };

const WORKSPACES = {
  items: [
    { id: "ws-1", name: "Alpha", access: ACCESS, template_id: "t1", provider_id: "p1", created_at: ISO, phase: "running", last_probe_ok: true, runtime_meta: {}, terminal_user_access: true, retention: "kept" },
    { id: "ws-2", name: "Beta", access: { owners: ["u-other"], grants: {}, public: false, public_tools: [], members: [], rev: 1 }, template_id: "t1", provider_id: "p1", created_at: ISO, phase: "running", last_probe_ok: true, runtime_meta: {}, terminal_user_access: true, retention: "kept" },
  ],
  total: 2,
};

const SESSION_ROW = {
  id: "sess-1",
  workspace_id: "ws-1",
  name: "Deploy check",
  status: "running",
  turn_status: "idle",
  turn_no: 2,
  binding: { kind: "agent", agent_id: "agent-1" },
  binding_epoch: 1,
  priority: 0,
  pause_requested: false,
  cancel_requested: false,
  interrupt_requested: false,
  created_at: ISO,
  last_seq: 5,
  next_unprocessed_seq: 6,
  usage: { total_input_tokens: 4200, total_output_tokens: 350, last_input_tokens: 4200 },
  context_length: 128000,
};

// Two more sessions so the audit panel and any session list read like a
// real install: one ended, one idle in the second workspace.
const SESSION_ROWS = [
  SESSION_ROW,
  {
    ...SESSION_ROW,
    id: "sess-2",
    name: "Weekly report",
    status: "ended",
    turn_status: "idle",
    ended_reason: "completed",
  },
  {
    ...SESSION_ROW,
    id: "sess-3",
    workspace_id: "ws-2",
    name: "Inbox triage",
    status: "waiting",
    turn_status: "idle",
  },
];

// What the open session started: one child that works, in another workspace.
const DESCENDANTS = {
  total: 1,
  running: 1,
  needs_person: 0,
  hidden: 0,
  items: [
    {
      session_id: "sess-3",
      name: "Inbox triage",
      workspace_id: "ws-2",
      workspace_name: "Beta",
      parent_session_id: "sess-1",
      depth: 1,
      status: "running",
      session_state: "running",
      needs_person: false,
      deletable: true,
      last_activity_at: ISO,
      below: { total: 0, running: 0, needs_person: 0 },
    },
  ],
};

// A realistic multi-turn log: a user ask, an assistant reply, a tool call
// with its result, and the closing assistant line. The session itself sits
// on a pending tool-approval gate (served below).
//
// The log is padded with filler rows so the transcript is TALLER than every
// gate viewport: that is the condition that pushed the composer off-screen
// when the flex chain was broken (the Fix 1 regression the composer check
// below guards).
const FILLER_ROWS = 24;
const MESSAGES = {
  items: [
    { seq: 1, kind: "user_input", created_at: ISO, payload: { text: "Check the deploy status and summarize." } },
    { seq: 2, kind: "assistant_token", created_at: ISO, payload: { text: "I will check the deploy status now." } },
    { seq: 3, kind: "tool_call", created_at: ISO, payload: { id: "tc-1", name: "run_shell", arguments: { command: "kubectl get pods -n prod" } } },
    { seq: 4, kind: "tool_result", created_at: ISO, payload: { call_id: "tc-1", output: "web-7f4 1/1 Running\napi-2be 1/1 Running\nworker-9c1 0/1 Pending", error: null } },
    { seq: 5, kind: "assistant_token", created_at: ISO, payload: { text: "Three pods are running; worker-9c1 is still pending." } },
    ...Array.from({ length: FILLER_ROWS }, (_, i) => ({
      seq: 6 + i,
      kind: i % 2 === 0 ? "user_input" : "assistant_token",
      created_at: ISO,
      payload: {
        text: `Filler row ${i + 1}: the transcript must stay taller than the viewport for this gate to mean anything.`,
      },
    })),
  ],
  total: 5 + FILLER_ROWS,
};

const SESSION_OPEN_REQUESTS = {
  items: [
    {
      session_id: "sess-1",
      kind: "approval",
      tool_call_id: "tc-2",
      gate_id: "gate-1",
      event_key: "tool_approval:sess-1:tc-2",
      parked_at: ISO,
      approvers: null,
      resume_metadata: {
        original_call: { id: "tc-2", name: "run_shell", arguments: { command: "kubectl rollout restart deploy/api" } },
      },
    },
  ],
};

// The turn summaries the trace drawer's turn navigator reads, and the tree
// of the newest populated turn: one model call and one tool round-trip in
// turn 0, a plain model call in turn 1.
const TURN_SUMMARIES = {
  session_id: "sess-1",
  total_turns: 2,
  turns: [
    { turn_no: 0, terminal_seq: 4, status: "completed", started_at: ISO, ended_at: ISO, duration_ms: 4200, llm_calls: 1, tool_calls: 1, error_count: 0, input_tokens: 4200, output_tokens: 350, wait_ms: 0 },
    { turn_no: 1, terminal_seq: 5, status: "completed", started_at: ISO, ended_at: ISO, duration_ms: 1800, llm_calls: 1, tool_calls: 0, error_count: 0, input_tokens: 0, output_tokens: 0, wait_ms: 0 },
  ],
};

const TIMELINE_MOCK = {
  turn_no: 1,
  terminal_seq: 5,
  status: "completed",
  started_at: ISO,
  ended_at: ISO,
  duration_ms: 1800,
  waits: [],
  children: [
    { kind: "llm_call", seq: 2, ts: ISO, model: "gpt-test", profile_id: "profile-main", provider_id: "provider-openai", input_tokens: 4200, output_tokens: 350, duration_ms: 1500, status: "ok", children: [] },
  ],
};

const YIELDS = {
  items: [
    { workspace_id: "ws-1", workspace_name: "Alpha", session_id: "sess-1", session_name: "Deploy check", kind: "approval", created_at: ISO },
  ],
  total: 1,
};

const AGENTS = {
  items: [
    { id: "agent-1", description: "Research agent", default_priority: 0, model: { profile_id: "profile-main" }, reasoning_only_retries: 0, turn_continuation_steps: 1, compaction_tool_access: false, allow_external_tools: false, use_workspace_instructions: true },
    { id: "agent-2", description: "Ops agent", default_priority: 0, model: { profile_id: "profile-main" }, reasoning_only_retries: 0, turn_continuation_steps: 1, compaction_tool_access: false, allow_external_tools: false, use_workspace_instructions: true },
  ],
  total: 2,
};

const PROVIDERS = {
  items: [
    { id: "provider-openai", provider: "openresponses", base_url: "https://api.example.invalid/v1" },
    { id: "provider-ollama", provider: "ollama", base_url: "http://127.0.0.1:11434" },
  ],
  total: 2,
};

const HEALTH = { status: "healthy", version: "0.5.0", worker_pool: { in_flight: 1, capacity: 8 } };

// Per-lane task counters: the dashboard's fleet telemetry cards read them.
const WORKERS_STATS = {
  items: [
    { worker: "worker-a", kind: "claim", status: "ok", tasks: 12, duration_sum_seconds: 3.4, duration_count: 12 },
    { worker: "worker-a", kind: "embed", status: "ok", tasks: 5, duration_sum_seconds: 1.0, duration_count: 5 },
  ],
};

const WORKERS = {
  items: [
    { id: "w-1", host: "host-a", pid: 101, label: "worker-a", capacity: 4, status: "active", in_flight: 1, last_heartbeat: ISO },
    { id: "w-2", host: "host-b", pid: 202, label: "worker-b", capacity: 4, status: "draining", in_flight: 0, last_heartbeat: ISO },
  ],
  total: 2,
};

const SETUP_STATE = {
  complete: true,
  missing: [],
  predicates: [
    { key: "llm_provider", label: "LLM provider", ok: true, detail: null },
    { key: "model_profile", label: "Model profile", ok: true, detail: null },
    { key: "default_workspace", label: "Default workspace", ok: true, detail: null },
  ],
};

const FILES = {
  items: [
    { path: "README.md", kind: "file", size_bytes: 1204, modified_at: ISO, origin: null },
    { path: "notes", kind: "dir", size_bytes: 0, modified_at: ISO, origin: null },
  ],
  offset: 0,
  length: 2,
  total: 2,
  path: ".",
};

// Both lists are there and long, so the message box must stay in view with them open.
const todoFile = (path, items) => {
  const lines = Array.from({ length: items }, (_, i) => `- [ ] T-${i + 1} Check part ${i + 1} of the report | high`);
  const content = `# Todos\n\n${lines.join("\n")}\n- [x] T-${items + 1} (2026-12-21) Collect the files\n`;
  return { path, content, size_bytes: content.length, etag: `etag-${path}` };
};
const TODOS = { workspace: todoFile("workspace.todo", 20), session: todoFile("todos/sess-1.todo", 12) };

const CONSOLE_CONFIG = { docs_url: "https://example.invalid/docs", version: "gate-1" };

// Exact path -> body. Query strings are ignored (the gate never searches).
// Anything else under /v1 answers 404 so a missing mock FAILS the gate
// instead of hiding behind a lenient default.
const API_ROUTES = {
  "GET /v1/auth/status": AUTH_STATUS,
  "GET /v1/capabilities": { version: "0.5.0", extras: {}, speech: { stt_configured: false, tts_configured: false } },
  "GET /v1/workspaces": WORKSPACES,
  "GET /v1/workspace_providers/_choices": { items: [{ id: "p1", kind: "local", label: "Local" }] },
  "GET /v1/sessions/sess-1": SESSION_ROW,
  "GET /v1/sessions/sess-1/messages": MESSAGES,
  "GET /v1/sessions/sess-1/descendants": DESCENDANTS,
  "GET /v1/sessions/sess-1/browser": { running: true, may_control: true },
  "GET /v1/workspaces/ws-1/sessions/sess-1/yields/pending": SESSION_OPEN_REQUESTS,
  "GET /v1/sessions/sess-1/waits": { items: [], total: 0 },
  "GET /v1/artifacts": { items: [], total: 0 },
  "GET /v1/sessions/sess-1/turns": TURN_SUMMARIES,
  "GET /v1/sessions/sess-1/turns/1/timeline": TIMELINE_MOCK,
  "GET /v1/yields/pending": YIELDS,
  "GET /v1/workspaces/ws-1/access": ACCESS,
  "GET /v1/workspaces/ws-1/files": FILES,
  "GET /v1/workspaces/ws-1/todos": TODOS,
  "POST /v1/sessions/find": { items: SESSION_ROWS, total: SESSION_ROWS.length },
  "POST /v1/auth/logout": { ok: true },
  "POST /v1/auth/logout-all": { ok: true },
  "GET /v1/agents": AGENTS,
  "GET /v1/model_profiles/choices": { items: [{ id: "profile-main", description: "Main profile" }], total: 1 },
  "GET /v1/health": HEALTH,
  "GET /v1/workers": WORKERS,
  "GET /v1/workers/stats": WORKERS_STATS,
  "GET /v1/setup/state": SETUP_STATE,
  "GET /v1/setup/protection": PROTECTION,
  "GET /v1/llm_providers": PROVIDERS,
  "GET /v1/llm_providers/_types": {
    openresponses: {
      label: "OpenResponses",
      config_fields: [
        { key: "url", label: "Base URL", type: "url", required: true },
        { key: "api_key", label: "API key (optional)", type: "password" },
      ],
      row_fields: [],
      discoverable: true,
      limits: true,
    },
    openchat: {
      label: "OpenAI-compatible Chat Completions (openchat)",
      config_fields: [
        { key: "url", label: "Base URL", type: "url", required: true },
        { key: "api_key", label: "API key (optional)", type: "password" },
      ],
      row_fields: [],
      discoverable: true,
      limits: true,
    },
  },
  "GET /v1/embedding_providers": { items: [{ id: "huggingface", provider: "huggingface" }], total: 1 },
  "GET /v1/ssp": { items: [{ id: "pgvector", provider: "pgvectorscale" }], total: 1 },
  "GET /v1/cross_encoder_providers": { items: [{ id: "huggingface-ce", provider: "huggingface" }], total: 1 },
  "GET /v1/workspace_providers": { items: [{ id: "local", provider: "local" }], total: 1 },
  "GET /v1/channel_providers": { items: [], total: 0 },
  "GET /v1/web_search_providers": { items: [{ id: "DuckDuckGo", provider_type: "duckduckgo" }], total: 1 },
  "GET /v1/web_fetch_providers": { items: [], total: 0 },
  "GET /v1/object_store_providers": { items: [{ id: "artifact-storage-default", provider: "db" }], total: 1 },
  "GET /v1/tts_providers": { items: [], total: 0 },
  "GET /v1/stt_providers": { items: [], total: 0 },
};

// ---- the mock server ----------------------------------------------------------

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".mjs": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".woff2": "font/woff2",
  ".woff": "font/woff",
  ".png": "image/png",
  ".ico": "image/x-icon",
  ".map": "application/json; charset=utf-8",
};

function sendJson(res, status, body, headers = {}) {
  const text = JSON.stringify(body);
  res.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Cache-Control": "no-store",
    ...headers,
  });
  res.end(text);
}

function startMockServer() {
  const server = createServer((req, res) => {
    const url = new URL(req.url ?? "/", "http://127.0.0.1");
    const pathname = url.pathname;

    // The SSE streams: the platform event stream and every workspace tap.
    // One "ready" event, then keep the connection open.
    if (
      pathname === "/v1/events/stream" ||
      /^\/v1\/workspaces\/[^/]+\/tap$/.test(pathname)
    ) {
      res.writeHead(200, {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        Connection: "keep-alive",
        "X-Accel-Buffering": "no",
      });
      res.write("event: ready\ndata: {}\n\n");
      const keepalive = setInterval(() => {
        try {
          res.write(": keepalive\n\n");
        } catch {
          clearInterval(keepalive);
        }
      }, 15_000);
      req.on("close", () => clearInterval(keepalive));
      return;
    }

    if (pathname === "/console/config.json") {
      sendJson(res, 200, CONSOLE_CONFIG);
      return;
    }

    if (pathname.startsWith("/v1/")) {
      const key = `${req.method} ${pathname}`;
      const body = API_ROUTES[key];
      if (body !== undefined) {
        sendJson(res, 200, body);
        return;
      }
      sendJson(res, 404, {
        type: "/errors/not-found",
        title: "Not found",
        status: 404,
        detail: `The gate mock has no route for ${key}`,
      });
      return;
    }

    if (pathname.startsWith("/console")) {
      // Static files first; anything else is an SPA route -> index.html.
      const relative = pathname.slice("/console".length) || "/";
      const candidate = path.normalize(path.join(DIST, relative));
      if (!candidate.startsWith(DIST)) {
        sendJson(res, 400, { title: "Bad path", status: 400 });
        return;
      }
      if (existsSync(candidate)) {
        const stat = statSync(candidate);
        const ext = path.extname(candidate).toLowerCase();
        res.writeHead(200, {
          "Content-Type": MIME[ext] ?? "application/octet-stream",
          "Content-Length": stat.size,
          "Cache-Control": "no-store",
          "Content-Security-Policy": CONSOLE_CSP,
          "X-Frame-Options": "SAMEORIGIN",
        });
        res.end(readFileSync(candidate));
        return;
      }
      const index = path.join(DIST, "index.html");
      if (!existsSync(index)) {
        sendJson(res, 500, { title: "dist missing", status: 500 });
        return;
      }
      const html = readFileSync(index);
      res.writeHead(200, {
        "Content-Type": MIME[".html"],
        "Content-Length": html.length,
        "Cache-Control": "no-store",
        "Content-Security-Policy": CONSOLE_CSP,
        "X-Frame-Options": "SAMEORIGIN",
      });
      res.end(html);
      return;
    }

    sendJson(res, 404, { title: "Not found", status: 404 });
  });
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      resolve({ server, baseUrl: `http://127.0.0.1:${address.port}` });
    });
  });
}

// ---- browser discovery --------------------------------------------------------

function findChrome() {
  const candidates = [];
  if (process.env.CHROME_PATH) candidates.push(process.env.CHROME_PATH);
  const cacheDir = path.join(homedir(), ".cache", "ms-playwright");
  if (existsSync(cacheDir)) {
    const dirs = readdirSync(cacheDir)
      .filter((d) => /^chromium(_headless_shell)?-\d+$/.test(d))
      .sort((a, b) => versionOf(b) - versionOf(a));
    for (const d of dirs) {
      const base = path.join(cacheDir, d);
      candidates.push(
        path.join(base, "chrome-linux64", "chrome"),
        path.join(base, "chrome-linux", "chrome"),
        path.join(base, "chrome-linux64", "headless_shell"),
        path.join(base, "chrome-linux", "headless_shell"),
      );
    }
  }
  candidates.push(
    "/snap/bin/chromium",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome",
  );
  for (const candidate of candidates) {
    if (existsSync(candidate)) return candidate;
  }
  return null;
}

function versionOf(dirName) {
  const match = /(\d+)$/.exec(dirName);
  return match ? Number(match[1]) : 0;
}

// ---- bundle budget gate -------------------------------------------------------

function bundleBudget() {
  const failures = [];
  const warnings = [];
  const html = readFileSync(path.join(DIST, "index.html"), "utf8");
  const refs = [...html.matchAll(/(?:src|href)="([^"]+)"/g)].map((m) => m[1]);
  let jsBytes = 0;
  let cssBytes = 0;
  for (const ref of refs) {
    const file = path.join(DIST, ref.replace(/^\/console\//, ""));
    if (!existsSync(file)) {
      failures.push(`index.html references a missing asset: ${ref}`);
      continue;
    }
    const raw = readFileSync(file);
    const gz = gzipSync(raw, { level: 9 }).length;
    if (ref.endsWith(".css")) cssBytes += gz;
    else if (/\.(js|mjs)$/.test(ref)) jsBytes += gz;
    // fonts and images are not part of the JS/CSS budget
  }
  const jsKiB = jsBytes / 1024;
  const cssKiB = cssBytes / 1024;
  if (jsKiB > JS_FAIL_KIB) {
    failures.push(`initial JS is ${jsKiB.toFixed(1)} KiB gzipped (FAIL above ${JS_FAIL_KIB} KiB)`);
  } else if (jsKiB > JS_BUDGET_KIB) {
    warnings.push(`initial JS is ${jsKiB.toFixed(1)} KiB gzipped (WARN above ${JS_BUDGET_KIB} KiB)`);
  }
  if (cssKiB > CSS_BUDGET_KIB) {
    failures.push(`initial CSS is ${cssKiB.toFixed(1)} KiB gzipped (FAIL above ${CSS_BUDGET_KIB} KiB)`);
  }
  // Lazy-only guard: the cold-boot document must not name any lazy surface.
  for (const token of ["FileViewer", "TerminalDrawer", "codemirror", "xterm", "mermaid"]) {
    if (html.toLowerCase().includes(token.toLowerCase())) {
      failures.push(`index.html references lazy surface "${token}"`);
    }
  }
  return { jsKiB, cssKiB, failures, warnings };
}

// ---- the browser matrix -------------------------------------------------------

const INIT_THEME = (theme) => `(() => {
  try { localStorage.setItem("primer.tweaks", JSON.stringify({ theme: ${JSON.stringify(theme)} })); } catch (e) {}
  window.__cls = 0;
  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) {
        if (!entry.hadRecentInput) window.__cls += entry.value;
      }
    }).observe({ type: "layout-shift", buffered: true });
  } catch (e) {}
})();`;

// The axe source is read once and handed to every page that needs it.
let axeSourceCache = null;
function axeSourceRef() {
  if (axeSourceCache == null) {
    axeSourceCache = readFileSync(
      path.join(ROOT, "node_modules", "axe-core", "axe.min.js"),
      "utf8",
    );
  }
  return axeSourceCache;
}

async function checkPage(page, route, viewport, theme) {
  const issues = [];
  const isPhone = viewport.width === 390;

  // Wait for the app to reach its ready state, then let late shifts settle.
  try {
    await page.waitForSelector(route.ready, { timeout: 12_000, state: "attached" });
  } catch {
    issues.push(`app never reached its ready state (waiting for ${route.ready})`);
  }
  await page.waitForTimeout(900);
  try {
    await page.evaluate(() => document.fonts.ready);
  } catch {
    // fonts API missing: not fatal.
  }

  // The studio session route must keep the composer inside the viewport: the
  // transcript can grow arbitrarily, but the chatbox can NEVER be pushed off
  // the bottom of the screen.
  if (route.composerInView) {
    const composer = await page.evaluate(() => {
      const el = document.querySelector('[data-testid="composer-input"]');
      if (el == null) return { found: false };
      const rect = el.getBoundingClientRect();
      const style = getComputedStyle(el);
      return {
        found: true,
        visible:
          style.display !== "none" &&
          style.visibility !== "hidden" &&
          rect.width > 0 &&
          rect.height > 0,
        inViewport: rect.top >= 0 && rect.bottom <= window.innerHeight,
        top: Math.round(rect.top),
        bottom: Math.round(rect.bottom),
        height: Math.round(rect.height),
        innerHeight: window.innerHeight,
      };
    });
    if (!composer.found) {
      issues.push("composer-in-viewport: no composer textarea on the page");
    } else if (!composer.visible) {
      issues.push(
        `composer-in-viewport: composer textarea is not visible (top ${composer.top}, bottom ${composer.bottom}, height ${composer.height})`,
      );
    } else if (!composer.inViewport) {
      issues.push(
        `composer-in-viewport: composer textarea sits outside the viewport (top ${composer.top}, bottom ${composer.bottom}, height ${composer.height}, innerHeight ${composer.innerHeight})`,
      );
    }
  }

  // Collected during load via listeners registered by the caller.
  issues.push(...page.__collected ?? []);

  // Horizontal overflow.
  const overflow = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  }));
  if (overflow.scrollWidth > overflow.innerWidth) {
    issues.push(
      `horizontal overflow: scrollWidth ${overflow.scrollWidth} > innerWidth ${overflow.innerWidth}`,
    );
  }

  // CLS.
  const cls = await page.evaluate(() => window.__cls ?? 0);
  if (cls > 0.1) {
    issues.push(`CLS ${cls.toFixed(3)} exceeds 0.1`);
  }

  // Dark first-paint ground check: on the dark theme the document root and
  // the body must never compute to pure white (a white flash before the
  // theme tokens land is the regression this guards).
  if (theme === "dark") {
    const paint = await page.evaluate(() => ({
      html: getComputedStyle(document.documentElement).backgroundColor,
      body: getComputedStyle(document.body).backgroundColor,
    }));
    if (paint.html === "rgb(255, 255, 255)") {
      issues.push("first-paint: documentElement computes to pure white on dark theme");
    }
    if (paint.body === "rgb(255, 255, 255)") {
      issues.push("first-paint: body computes to pure white on dark theme");
    }
  }

  if (isPhone) {
    // Input font sizes: zero iOS auto-zoom means >= 16px everywhere.
    const smallInputs = await page.evaluate(() => {
      const out = [];
      for (const el of document.querySelectorAll("input, textarea, select")) {
        const style = getComputedStyle(el);
        if (style.display === "none" || style.visibility === "hidden") continue;
        const size = parseFloat(style.fontSize);
        if (size < 16) {
          out.push({ tag: el.tagName.toLowerCase(), size });
        }
      }
      return out;
    });
    for (const item of smallInputs) {
      issues.push(`input font-size ${item.size}px < 16px on mobile (${item.tag})`);
    }

    // Touch targets: every visible interactive element >= 44px tall
    // (>= 40px when explicitly marked data-compact-chip).
    const smallTargets = await page.evaluate(() => {
      const out = [];
      const seen = new Set();
      for (const el of document.querySelectorAll("button, a[href], [role='tab']")) {
        const style = getComputedStyle(el);
        if (style.display === "none" || style.visibility === "hidden") continue;
        const rect = el.getBoundingClientRect();
        if (rect.width === 0 || rect.height === 0) continue;
        if (rect.bottom <= 0 || rect.top >= window.innerHeight) continue;
        if (rect.right <= 0 || rect.left >= window.innerWidth) continue;
        const compact = el.hasAttribute("data-compact-chip");
        const min = compact ? 40 : 44;
        if (rect.height < min) {
          const tag = el.tagName.toLowerCase();
          const label = el.getAttribute("aria-label");
          const text = (el.textContent ?? "").trim().slice(0, 30);
          out.push({
            selector: `${tag}${label ? `[aria-label="${label}"]` : text ? `"${text}"` : ""}`,
            height: Math.round(rect.height * 10) / 10,
            min,
          });
        }
      }
      return out;
    });
    for (const item of smallTargets) {
      issues.push(`touch target ${item.selector} is ${item.height}px tall (needs >= ${item.min}px)`);
    }
  }

  // axe-core WCAG 2.x AA. The source rides an init script (CDP-injected, so
  // the page CSP never sees it); if that ever fails to land, evaluate it
  // into the page as a fallback.
  const hasAxe = await page
    .evaluate(() => typeof window.axe === "object")
    .catch(() => false);
  if (!hasAxe) {
    await page.evaluate(axeSourceRef()).catch(() => undefined);
  }
  const axeAvailable = await page
    .evaluate(() => typeof window.axe === "object")
    .catch(() => false);
  if (axeAvailable) {
    const violations = await page.evaluate(async () => {
      const results = await window.axe.run(document, {
        runOnly: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"],
      });
      return results.violations.map((v) => ({
        id: v.id,
        impact: v.impact ?? "unknown",
        nodes: v.nodes.slice(0, 3).map((n) => n.html.slice(0, 160)),
      }));
    });
    for (const v of violations) {
      if (v.impact === "critical" || v.impact === "serious") {
        issues.push(
          `axe ${v.id} (${v.impact}): ${v.nodes.join(" | ")}`,
        );
      }
    }
    // Moderate/minor violations are reported but never fail the gate.
    const minor = violations.filter(
      (v) => v.impact !== "critical" && v.impact !== "serious",
    );
    if (minor.length > 0) {
      page.__axeMinor = minor;
    }
  } else {
    issues.push("axe-core is not available in the page");
  }

  return issues;
}

// ---- the Select-above-Sheet interaction check ------------------------------

// The real-browser proof of the portal z-index fix: a Select opened inside a
// Sheet (a modal) must render ABOVE the modal scrim and stay clickable. Runs
// once, desktop dark, on the platform providers route.
async function checkSelectAboveSheet(browser, baseUrl) {
  const issues = [];
  const context = await browser.newContext({
    viewport: { width: 1440, height: 900 },
    colorScheme: "dark",
  });
  const page = await context.newPage();
  page.on("console", (msg) => {
    if (msg.type() === "error") issues.push(`console.error: ${msg.text()}`);
  });
  page.on("pageerror", (err) => issues.push(`pageerror: ${err.message}`));
  try {
    await page.goto(`${baseUrl}/console/platform/providers`, {
      waitUntil: "domcontentloaded",
      timeout: 30_000,
    });
    await page.waitForSelector('[role="tablist"]', {
      timeout: 12_000,
      state: "attached",
    });
    // Open the register-provider Sheet.
    await page.getByRole("button", { name: "New llm" }).click();
    const trigger = page.locator('[aria-label="Provider backend"]');
    await trigger.click();
    // The dropdown must appear (visible = above the Sheet, hit-testable).
    // Pick the "Chat Completions" backend by its label: the z-index proof
    // is the option being visible and clickable above the Sheet scrim, and
    // the trigger reading the label afterwards proves the pick landed.
    const option = page.locator('[role="option"]', {
      hasText: "Chat Completions",
    });
    await option.waitFor({ state: "visible", timeout: 5_000 });
    await option.click();
    await page
      .waitForFunction(
        () =>
          (
            document.querySelector('[aria-label="Provider backend"]')
              ?.textContent ?? ""
          ).includes("Chat Completions"),
        { timeout: 5_000 },
      )
      .catch(() =>
        issues.push("select-above-sheet: the picked backend never reached the trigger"),
      );
    const triggerText = ((await trigger.textContent()) ?? "").trim();
    if (!triggerText.includes("Chat Completions")) {
      issues.push(
        `select-above-sheet: trigger reads "${triggerText}" after picking the Chat Completions backend`,
      );
    }
    // Escape closes the Sheet again.
    await page.keyboard.press("Escape");
    await page
      .waitForSelector('[role="dialog"]', { state: "detached", timeout: 5_000 })
      .catch(() =>
        issues.push("select-above-sheet: Escape did not close the Sheet"),
      );
  } catch (err) {
    issues.push(
      `select-above-sheet: ${err instanceof Error ? err.message : String(err)}`,
    );
  } finally {
    await context.close();
  }
  return issues;
}


// ---- the prefers-reduced-motion check --------------------------------------

// Under prefers-reduced-motion: reduce the page must still show its content
// (the h1 and the main content at full opacity) and every animation must
// stand down (animation-duration at or below 0.01s). Runs once, desktop
// dark 1440x900, on the platform providers route.
async function checkReducedMotion(browser, baseUrl) {
  const issues = [];
  const context = await browser.newContext({
    viewport: { width: 1440, height: 900 },
    colorScheme: "dark",
    reducedMotion: "reduce",
  });
  const page = await context.newPage();
  page.on("console", (msg) => {
    if (msg.type() === "error") issues.push(`console.error: ${msg.text()}`);
  });
  page.on("pageerror", (err) => issues.push(`pageerror: ${err.message}`));
  try {
    await page.goto(`${baseUrl}/console/platform/providers`, {
      waitUntil: "domcontentloaded",
      timeout: 30_000,
    });
    await page.waitForSelector('[role="tablist"]', {
      timeout: 12_000,
      state: "attached",
    });
    await page.waitForTimeout(600);
    const report = await page.evaluate(() => {
      const h1 = document.querySelector("h1");
      const main = document.querySelector("main");
      const opacityOf = (el) =>
        el == null ? 0 : Number(getComputedStyle(el).opacity);
      let maxDuration = 0;
      for (const el of document.querySelectorAll("*")) {
        const style = getComputedStyle(el);
        const raw = style.animationDuration ?? "0s";
        for (const part of raw.split(",")) {
          const trimmed = part.trim();
          const seconds = trimmed.endsWith("ms")
            ? parseFloat(trimmed) / 1000
            : parseFloat(trimmed);
          if (Number.isFinite(seconds) && seconds > maxDuration) {
            maxDuration = seconds;
          }
        }
      }
      return {
        h1Opacity: opacityOf(h1),
        mainOpacity: opacityOf(main),
        maxDuration,
      };
    });
    if (report.h1Opacity < 0.99) {
      issues.push(
        `reduced-motion: h1 opacity ${report.h1Opacity} < 0.99 under prefers-reduced-motion`,
      );
    }
    if (report.mainOpacity < 0.99) {
      issues.push(
        `reduced-motion: main opacity ${report.mainOpacity} < 0.99 under prefers-reduced-motion`,
      );
    }
    if (report.maxDuration > 0.01) {
      issues.push(
        `reduced-motion: an animation still runs ${report.maxDuration}s under prefers-reduced-motion`,
      );
    }
  } catch (err) {
    issues.push(
      `reduced-motion: ${err instanceof Error ? err.message : String(err)}`,
    );
  } finally {
    await context.close();
  }
  return issues;
}

// ---- main ---------------------------------------------------------------------

async function main() {
  const args = process.argv.slice(2);
  const urlIndex = args.indexOf("--url");
  const liveUrl = urlIndex >= 0 ? args[urlIndex + 1] : null;

  console.log("UX GATE");
  console.log("=======");

  const failures = [];

  // 1. Bundle budget (dist only).
  if (!liveUrl) {
    if (!existsSync(path.join(DIST, "index.html"))) {
      console.log("FAIL: dist/index.html missing. Run `pnpm build` first.");
      process.exit(1);
    }
    const budget = bundleBudget();
    const status = budget.failures.length > 0 ? "FAIL" : "PASS";
    console.log(
      `bundle budget: initial JS ${budget.jsKiB.toFixed(1)} KiB gz, initial CSS ${budget.cssKiB.toFixed(1)} KiB gz -> ${status}`,
    );
    for (const issue of budget.warnings) console.log(`  WARN ${issue}`);
    for (const issue of budget.failures) {
      console.log(`  FAIL ${issue}`);
      failures.push(`bundle: ${issue}`);
    }
  } else {
    console.log("bundle budget: SKIPPED (--url mode reads no dist)");
  }

  // 2. Browser discovery.
  const chromePath = findChrome();
  if (chromePath == null) {
    console.log("FAIL: no Chromium found. Set CHROME_PATH or install one under ~/.cache/ms-playwright.");
    process.exit(1);
  }
  console.log(`browser: ${chromePath}`);

  // 3. Server.
  let server = null;
  let baseUrl = liveUrl;
  if (!liveUrl) {
    ({ server, baseUrl } = await startMockServer());
    console.log(`server: ${baseUrl} (mock)`);
  }

  const axeSource = axeSourceRef();

  const browser = await chromium.launch({
    executablePath: chromePath,
    headless: true,
    args: ["--no-sandbox", "--disable-dev-shm-usage"],
  });

  let totalIssues = 0;
  const rows = [];
  try {
    for (const viewport of VIEWPORTS) {
      for (const theme of THEMES) {
        const context = await browser.newContext({
          viewport: { width: viewport.width, height: viewport.height },
          colorScheme: theme,
        });
        await context.addInitScript(INIT_THEME(theme));
        // axe rides the init script too: CDP injection bypasses the page
        // CSP, so the strict policy never blocks it.
        await context.addInitScript({
          content: axeSource + "\nwindow.axe = window.axe ?? axe;",
        });

        for (const route of ROUTES) {
          const page = await context.newPage();
          const collected = [];
          page.__collected = collected;
          page.on("console", (msg) => {
            if (msg.type() === "error") collected.push(`console.error: ${msg.text()}`);
          });
          page.on("pageerror", (err) => collected.push(`pageerror: ${err.message}`));
          page.on("requestfailed", (req) => {
            const failure = req.failure();
            const text = failure ? failure.errorText : "failed";
            // An aborted fetch (a query torn down on unmount) is harmless.
            if (!/ERR_ABORTED/i.test(text)) collected.push(`requestfailed: ${req.url()} (${text})`);
          });
          page.on("response", (res) => {
            if (res.status() >= 400) collected.push(`HTTP ${res.status()}: ${res.url()}`);
          });

          let issues;
          try {
            await page.goto(`${baseUrl}${route.path}`, {
              waitUntil: "domcontentloaded",
              timeout: 30_000,
            });
            issues = await checkPage(page, route, viewport, theme);
          } catch (err) {
            issues = [`navigation failed: ${err instanceof Error ? err.message : String(err)}`];
          }

          const label = `${viewport.name} ${theme} ${route.name}`;
          if (issues.length === 0) {
            rows.push(`${label.padEnd(46)} PASS`);
          } else {
            rows.push(`${label.padEnd(46)} FAIL (${issues.length})`);
            for (const issue of issues) {
              console.log(`  ${label}: ${issue}`);
            }
            totalIssues += issues.length;
            failures.push(...issues.map((i) => `${label}: ${i}`));
          }
          await page.close();
        }
        await context.close();
      }
    }

    // The Select-above-Sheet check rides the same server + browser.
    const selectIssues = await checkSelectAboveSheet(browser, baseUrl);
    if (selectIssues.length === 0) {
      rows.push("select-above-sheet 1440x900 dark               PASS");
    } else {
      rows.push(
        `select-above-sheet 1440x900 dark          FAIL (${selectIssues.length})`,
      );
      for (const issue of selectIssues) {
        console.log(`  select-above-sheet: ${issue}`);
      }
      totalIssues += selectIssues.length;
      failures.push(...selectIssues.map((i) => `select-above-sheet: ${i}`));
    }

    // The reduced-motion check rides the same server + browser.
    const motionIssues = await checkReducedMotion(browser, baseUrl);
    if (motionIssues.length === 0) {
      rows.push("reduced-motion 1440x900 dark               PASS");
    } else {
      rows.push(
        `reduced-motion 1440x900 dark          FAIL (${motionIssues.length})`,
      );
      for (const issue of motionIssues) {
        console.log(`  reduced-motion: ${issue}`);
      }
      totalIssues += motionIssues.length;
      failures.push(...motionIssues.map((i) => `reduced-motion: ${i}`));
    }
  } finally {
    await browser.close();
    if (server != null) {
      server.closeAllConnections();
      await new Promise((resolve) => server.close(resolve));
    }
  }

  console.log("");
  console.log("matrix results:");
  for (const row of rows) console.log(`  ${row}`);
  console.log("");
  if (totalIssues === 0) {
    console.log("UX GATE: PASS");
    process.exit(0);
  }
  console.log(`UX GATE: FAIL (${totalIssues} issues)`);
  process.exit(1);
}

main().catch((err) => {
  console.error("UX GATE: FAIL (harness error)");
  console.error(err);
  process.exit(1);
});