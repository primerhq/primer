# Console

## 1. Purpose

The operator console is a real-build single-page app under `web/` (Vite,
React 19, TypeScript) that the FastAPI server serves at `/console/`. It is
the only console: the legacy no-build JSX stack that used to live under `ui/`
(transpiled at startup through `py-mini-racer`) was retired at the 6B
cutover, together with the startup bundler (`primer/api/_jsx_bundle.py`).
The one piece of the legacy tree that survives is `ui/canvas/`, the canvas
frame source that `primer/canvas/frame.py` serves at `GET /canvas/frame`
and that `primer/canvas/html_check.py` checks with `py-mini-racer`; it is
packaged at `primer/_ui/canvas` and documented in [canvas](canvas.md).
Beside it, `ui/artifacts/primer.js` is the script that artifact pages load.
The build has a second page, `web/artifact.html` with `web/src/artifact/`:
the bar and the frame around an artifact at `/a/<address>`. It also asks the
viewer what the page may do and makes its calls to the API
([rest-api](../architecture/rest-api.md), "Calls of an artifact page").
The shared browser substrate and the pages built on it are documented in
[ui-foundation](ui-foundation.md) and [ui-pages](ui-pages.md); the HTTP
contract everything below rides on is
[rest-api](../architecture/rest-api.md).

## 2. Conceptual model

One SPA, one router (`react-router-dom`, basename `/console`), three
areas: `/studio` (session workspaces), `/platform` (providers, agents, graphs,
toolsets, tools, collections, channels, triggers, governance), and `/system`
(dashboard, users, approvals, audit, secrets, web settings, self-repair).
Everything passes through a single `AuthGate` that owns the ordering of the
unauthenticated states (loading, unreachable, register, login, forced password
rotation, restricted role, first-run setup) and hands over the shell only when
the install is ready; an admin may skip the setup wizard into the shell and
finish setup later.

Server state never lives in components: it lives in the TanStack Query cache,
and freshness is PUSHED from the server, not polled. `GET /v1/events/stream`
is a server-sent-events stream; each platform event maps onto the query keys
it invalidates (`web/src/api/event-stream.ts`), so a session turn, an
approval, or an agent edit repaints whatever screen holds that row without a
timer. Lists the server does not announce are polled, and a hidden tab holds
no stream (see [ui-foundation](ui-foundation.md)). UI state (palette open, open dialogs, open tabs, theme
preferences, stream status) lives in small Zustand stores.

The build output (`web/dist`) is force-included into the wheel as
`primer/_ui_dist`; `_resolve_console_dist_dir()` in
`primer/api/_app_middleware.py` prefers the packaged copy and falls back to
the repo-root `web/dist` for an editable or source checkout, so a dev tree
without the build simply skips the mount and boots cleanly. A standard wheel
build is different: `hatch_build.py` refuses one without a built `web/dist`,
as it does without the wiki, and the sdist carries both so that a wheel can
be built from it. The release workflow builds the console before `uv build`,
in its test job (before the tag) and in the job that uploads to PyPI. Old
`/console-next` bookmarks get a 307 redirect to the matching `/console`
route, so a stale bookmark lands on the console instead of a 404.

## 3. Architecture patterns implemented

- Strict CSP by construction: the server serves `script-src 'self'` for
  `/console/*` with neither `unsafe-eval` nor `unsafe-inline`
  (`_CONSOLE_CSP` in `primer/api/_app_middleware.py`). The SPA therefore
  carries no inline scripts and no runtime code evaluation; the legacy
  console needed both (an inline theme bootstrap and html2canvas), which is
  exactly the containment a real build buys. The theme is applied before
  first paint by `web/public/theme-init.js`, an external script the CSP
  allows.
- Interaction-gated lazy chunks: the first paint carries the shell only; the
  dialogs, command palette, studio layout, and the heavy viewers (terminal,
  graph editor, code editors, canvas) arrive as lazy chunks on first use. The
  bundle budget (section 9) enforces the result.
- Accessibility from primitives: dialogs, tabs, selects, switches, and
  tooltips are Radix UI primitives, and the quality gate runs axe-core WCAG
  2.x AA over every viewport and theme.
- Virtualized transcript: long session transcripts render through
  `@tanstack/react-virtual`, so turn count does not bound frame cost.
- `Multiplexed Chat` (`web/src/features/studio/multiplex/`): a session and
  everything below it in one list, fed by one live stream for the whole tree
  (`retainTreeTap` in `session/tap-hub.ts`, the route in `session_tap.py`),
  because a browser allows six connections to one server. Each session has the
  one store its own view uses. `merge.ts` orders rows by time and holds back
  those older than the point every session is read to, so loading more adds
  nothing between rows already read. A child's tool calls, thoughts and steps
  fold into one line, which grows until any session adds a row that does not
  fold. At most 50 sessions are drawn, the top one and the newest below it, and
  each keeps the colour it was given while the view is open (`lanes.ts`,
  `--lane-N` in `tokens.css`).
- Rich answers (`web/src/features/studio/session/answer-parts/`): an answer can
  hold parts written like JSX. `read.ts` reads a fixed set of names and literal
  values; nothing in an answer runs, and whatever is not a part stays text.
  Parts are drawn only under `AnswerBoxContext`, so files and documents show the
  tag as it was written. A suggested reply fills the message box and never
  sends: what an agent was talked into writing must not speak for the person.
  An empty `AnswerBoxContext` is an answer the box does not send to (a child's
  in `Multiplexed Chat`, any for a person who may only read): its reply is only
  words.
- Live blocks (`session/LiveBlock.tsx`, `web/src/live/`): a closed `jsx live`
  fence in an answer runs in a sealed frame once the answer is complete; until
  then, and anywhere else, it is a code block.
  The page is `GET /live-answer/frame?v=<version>`
  (`primer/canvas/live_answer.py`): one page made of `web/dist/live` (built by
  `vite.live.config.ts` with React, the parts and the compiler `sucrase`, which
  the console's bundle never holds), fonts inlined. The response headers are the
  lock: the policy gives the frame an opaque origin and no load by address, and
  the console's `frame-src 'self'` keeps it from navigating elsewhere.
  `Connection-Allowlist: ()` is sent for what no policy rule covers; a browser
  that does not know the header still leaves a low-level way out, so a block is
  no place for secrets. The two sides talk over one `MessageChannel`: source and
  theme go in; `ready`, `size` and `error` come out, each checked, cut and
  clamped (`protocol.ts`). A block is noted while it starts (`localStorage`) and
  while a page shows it (`sessionStorage`, cleared at `pagehide`); a note found
  at the next load means the block waits for Run.
- Wire contract from the server schema: `web/scripts/gen-api-types.mjs`
  generates `web/src/api/schema.d.ts` from the running server's OpenAPI schema
  (`pnpm gen:api`); API types are generated, not hand-maintained.
- To-do lists (`web/src/features/studio/todos/`): `todo-format.ts` is the only
  reader of `.todo` files, and it keeps a line that looks like an item and is
  not one as a stray, so a hand edit never hides a row. `TodoPanel`, above the
  message box, reads `GET /v1/workspaces/{wid}/todos?session_id=` and draws
  nothing without a list with rows. No server event announces a list, so it
  reads again after a `tool_result` frame of any session on the tap (at most
  once a second, `use-tool-result-refresh.ts`), after a save in the console and
  every `UNANNOUNCED_POLL_MS`. A `.todo` file tab opens on the same list
  (List | Code) and follows the same signals while nothing is unsaved.

## 4. Code layout

```
web/
  index.html, vite.config.ts, vite.live.config.ts, vitest.config.ts,
  biome.json, package.json
  public/                   theme-init.js, fonts, brand assets
  scripts/
    gen-api-types.mjs    OpenAPI schema -> src/api/schema.d.ts
    ux-gate.mjs          the quality gate (bundle budget + browser matrix)
  src/
    main.tsx             the mount
    live/                the sealed frame of a live block: its own build
    App.tsx              the router; AuthGate, routes, dialogs, palette
    api/                 the HTTP client, the SSE event stream, query keys,
                         the generated schema + types
    components/ui/       the shared primitives (Button, Dialog, Tabs, ...)
    features/
      auth/              AuthGate, the gate screens, the setup wizard
      shell/             the chrome: activity rail, topbar, mobile nav,
                         global shortcuts
      studio/            the session area: layout, transcript, tabs, panels,
                         canvas, terminal, viewers
      platform/          the management area: one page per entity kind,
                         shared CRUD + bulk-action kit
      system/            dashboard, users, approvals, audit, secrets, ...
      palette/           the Ctrl+K command palette
    stores/              Zustand stores (preferences)
    lib/                 cn, notify, time, viewport, the open-state stores
    styles/              Tailwind v4 entry + the OKLCH design tokens
    test/                vitest setup
```

The server-side glue lives in `primer/api/_app_middleware.py`
(`_CONSOLE_CSP`, `_ConsoleStaticFiles`, `_mount_console`,
`_resolve_console_dist_dir`) and is wired by `primer/api/app.py`.

## 5. Data model

Server entities are typed from the generated OpenAPI schema; query keys are
centralized in `web/src/api/query-client.ts` so invalidation has one vocabulary.
The SSE payload is one row of the platform event log (`primer/model/event.py`
Event, redacted for visibility); `invalidateQueriesForEvent` maps event type
prefixes (`session.*`, `approval.*`, `workspace.*`, `agent.*`, `graph.*`) onto
the keys they refresh. Client state is deliberately small: the palette and
dialog stores coordinate mounts that must not know where they live, and the
preferences store restores the per-user theme.

## 6. Lifecycle

Boot: the gate reads `/v1/auth/status` and renders, in order: a calm skeleton
while loading, a retry banner when the server is unreachable or answers
unexpectedly, the register screen when no account exists, the login screen
without a session, the change-password screen on forced rotation, the
restricted screen, and finally the first-run setup wizard for an admin (or a
waiting screen for anyone else). Only then do the routes render, and only then
does the SSE stream connect.

Session expiry: the API client's 401 probe fires `primer:session-expired`; the
gate clears the query cache, re-reads auth status, drops back to the sign-in
screen, and toasts why. A setup skip is per-session state: it clears on
session end or logout.

Reload: `/console/<any client route>` that is not a static asset is
answered with `index.html` under `no-cache`, so the client-side router renders
the route after a page reload; a genuinely missing asset is a real 404.

## 7. Persistence

Client-side only, and deliberately thin: the theme preference persists per
user in `localStorage` (restored on boot), the studio layout (with the folded
to-do cards) and the mobile viewport escape hatch likewise. No server state is cached to disk; the query cache dies with
the document.

## 8. Public surfaces

- `GET /console/` - the SPA shell (`index.html`, `no-cache`).
- `GET /console/assets/*` - content-hashed bundles, immutable one-year cache.
- `GET /console/config.json` - the server-side flags (`docs_url`, running
  version, `live_frame`), `no-cache`; the SPA reads it instead of needing an
  inline script.
- `GET /live-answer/frame` - the sealed page of a live block, outside `/v1` and
  without auth: it is the same for everyone.
- `GET /console-next` and `GET /console-next/<path>` - 307 redirects to the
  matching `/console` route, kept alive for old bookmarks.
- `GET /v1/events/stream` - the SSE stream the console consumes (served by the
  events router, not by the static mount).
- Keyboard: `Ctrl+K` / `Cmd+K` opens the command palette; `Alt+N` opens the
  new-session dialog; the studio's own bindings gate on the area.
- Mobile: below the `md` band the desktop rail yields to a bottom navigation
  bar loaded on demand.

## 9. Internal contracts

- The CSP string is pinned in three places that must agree: the server
  (`_CONSOLE_CSP`), the unit tests, and the gate script. The policy is
  strict by intent; the middleware assigns it directly, never `setdefault`.
- Bundle budget: initial JS under 140 KiB gzipped (hard fail above 145),
  initial CSS under 25 KiB gzipped; the gate reads `web/dist` and fails the
  run above the limits.
- Quality gate: `pnpm ux:gate` runs a real-browser matrix (four viewports
  including 320x568, two themes, four routes) checking page errors, console
  errors including CSP refusals, failed requests, horizontal overflow, CLS,
  mobile touch targets, input font sizes, and axe-core AA violations. It exits
  non-zero on any failure; CI runs it in the `web-console` job.
- Repo constraints the web code obeys: no inline scripts (the CSP forbids
  them); no text under the design system's minimum size; `ui/canvas/` is
  untouched by web work (it is the canvas frame source, section 1).

## 10. Testing patterns

- Unit: Vitest + happy-dom + Testing Library, colocated `*.test.tsx` files
  (`pnpm test`); the auth gate, palette, tabs, and primitive behaviors are
  covered there.
- Mount contract: `tests/api/test_console_mount.py` pins the strict CSP,
  immutable asset headers, SPA fallback, the config route, the `/console/canvas/*`
  404 guard, and the `/console-next` redirects, against a synthetic build
  directory.
- Live smoke: `tests/ui_e2e/test_console_smoke.py` loads the SPA against a
  live server (gated on `PRIMER_RUN_UI_E2E=1` like the rest of that
  directory) and checks the served CSP, zero page errors, the three areas,
  and the command palette; it skips when the server has no build to serve.
- Gate: `web/scripts/ux-gate.mjs` (section 9) is the release-quality check;
  the CI `web-console` job runs typecheck, lint, tests, build, and the gate.

## 11. Historical decisions

- The legacy console shipped without a build step: `ui/` was JSX transpiled
  at startup inside an embedded V8 isolate (`py-mini-racer`), and its HTML
  carried inline scripts and vendored UMD bundles. That shape forced a weak
  CSP (the legacy policy allowed `unsafe-eval` and `unsafe-inline`). The
  cutover kept the parallel `/console-next` mount frozen until the final
  approval, then flipped `/console` to the built SPA, deleted the startup
  bundler and the legacy `ui/` tree, and left `ui/canvas/` (the canvas frame
  source) and `py-mini-racer` (still required by `primer/canvas/html_check.py`)
  in place.
- Push over polling: the legacy console refreshed on timers. The console
  consumes the events stream and invalidates query keys, so the server drives
  freshness; the stream store reports its own status for the shell's live pill.
- The setup wizard may be skipped: the first milestone gated the whole shell
  behind a completed setup; operators with an existing install found the wizard
  in the way, so "Skip to console" unlocks the shell (SSE included) and setup
  becomes a System-area task.
- The escape hatches to the retired console are gone: during the strangler
  window the account menu, the mobile More tab and the command palette each
  carried a link back to the legacy console. At the cutover those links were
  removed with the legacy tree; there is nothing left to escape to.