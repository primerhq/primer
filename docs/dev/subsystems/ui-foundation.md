# UI Foundation

## 1. Purpose

The UI foundation is the shared substrate every console surface is built on.
It lives under `web/src/`: the typed HTTP client and the SSE event-stream
client (`web/src/api/`), the centralized query-key vocabulary, the design
tokens and Tailwind v4 entry (`web/src/styles/`), the shared UI primitives
(`web/src/components/ui/`), the pre-paint theme bootstrap
(`web/public/theme-init.js`), and the test setup (`web/src/test/`). The
foundation owns the cross-cutting concerns so that no page has to reinvent
them: the REST + ProblemDetails contract, push-driven cache invalidation,
the theme, and the accessible primitive layer.

This doc is about the shared foundation only. The console as a served
product (the mount, the CSP, the quality gate, the packaging) is
[ui-console-next](ui-console-next.md); the per-area composition (the shell
chrome, the studio, the platform pages, the system views) is
[ui-pages](ui-pages.md). The HTTP contract everything below rides on is
[rest-api](../architecture/rest-api.md).

The legacy foundation this replaced (the `window.primerApi` global namespace
under `ui/foundation/`, polled reads, the startup JSX bundler) was retired
at the 6B cutover; what survives of the legacy tree is `ui/canvas/`
(see [canvas](canvas.md)). `ui/artifacts/primer.js`, the script that artifact
pages load, lives beside it.

## 2. Conceptual model

One SPA, served from the same FastAPI origin as the REST API, built by a real
bundler (Vite) with a locked content-security policy: `script-src 'self'`,
no inline scripts, no runtime code evaluation. Everything the browser loads
is either the app's own hashed bundle or an allowlisted external script
(`theme-init.js`).

Server state never lives in components: it lives in the TanStack Query
cache. Freshness is pushed, not polled: `GET /v1/events/stream` is a
server-sent-events stream, and each platform event maps onto the query keys
it invalidates, so a change on the server repaints exactly the screens that
hold the affected rows. UI state (palette open, open dialogs, theme, stream
status) lives in small Zustand stores.

The design system is an OKLCH token set (`web/src/styles/tokens.css`) with
self-hosted IBM Plex fonts, validated by automated WCAG AA contrast tests;
the primitives are Radix-based so focus, keyboard and screen-reader behavior
comes from the platform primitives rather than hand-rolled listeners.

## 3. Architecture patterns implemented

- **Typed client with the ProblemDetails contract.** `apiFetch`
  (`web/src/api/client.ts`) resolves bare or `/v1`-prefixed paths to `/v1/*`
  (console and canvas paths pass through unchanged), sends
  `credentials: "same-origin"`, and parses every error response as an RFC 7807
  envelope into a typed `ApiError` (`type`, `status`, `title`, `detail`,
  `requestId`, `fieldErrors`). This is the consumer side of the contract
  documented in [rest-api](../architecture/rest-api.md): the backend emits
  `application/problem+json` with `extensions.request_id` and
  `extensions.errors`, and the client reads exactly those fields.
- **Push over polling.** The SSE client (`web/src/api/event-stream.ts`)
  consumes `/v1/events/stream` and maps event-type prefixes
  (`session.*`, `approval.*`, `workspace.*`, `agent.*`, `graph.*`) onto the
  query keys they refresh (`web/src/api/query-client.ts`, and `PAGE_KEYS` in
  the client for the Platform and System pages); the stream store reports its
  own connection status for the shell's live indicator. The server does not
  announce every list (triggers, channels, secrets, users and several provider
  kinds among them): those are read every 30 s (`useListPollMs`). A query with
  `meta.heldByForm` (the row behind an open edit form) is left alone, so a
  refresh cannot overwrite what is being typed.
- **A hidden tab holds no stream.** A browser allows six HTTP/1.1 connections
  to one server and each stream holds one, so ten seconds after a tab is
  hidden both the events stream and the workspace tap close
  (`web/src/api/visibility.ts`). Shown again, they resume from `after_id` and
  the tap cursor, and the active queries are read once. Windows that are all
  visible still share the six connections.
- **Generated wire types.** `web/scripts/gen-api-types.mjs` generates
  `web/src/api/schema.d.ts` from the running server's OpenAPI schema
  (`pnpm gen:api`); API types are generated, not hand-maintained.
- **Strict CSP by construction.** The server serves `script-src 'self'` for
  `/console/*` (`_CONSOLE_CSP` in `primer/api/_app_middleware.py`) with
  neither `unsafe-eval` nor `unsafe-inline`; the SPA therefore carries no
  inline scripts and no runtime code evaluation. The theme is applied before
  first paint by `theme-init.js`, an external script the CSP allows.
- **Accessibility from primitives.** Dialogs, tabs, selects, switches,
  tooltips and menus are Radix UI primitives; the quality gate runs axe-core
  WCAG 2.x AA over every viewport and theme.
- **Virtualized transcript.** Long session transcripts render through
  `@tanstack/react-virtual`, so turn count does not bound frame cost.

## 4. Code layout

```
web/
  index.html                  the document; %BASE_URL% asset placeholders
  vite.config.ts              base "/console/", the dev proxy
  vitest.config.ts            the unit-test config (maxWorkers: 2)
  public/theme-init.js        the pre-paint theme bootstrap (external script)
  public/fonts/, public/brand/  self-hosted fonts and brand assets
  scripts/gen-api-types.mjs   OpenAPI schema -> src/api/schema.d.ts
  scripts/ux-gate.mjs         the quality gate (bundle budget + browser matrix)
  src/
    main.tsx                  the mount
    App.tsx                   the router; AuthGate, routes, dialogs, palette
    api/client.ts             apiFetch, ApiError, the session-expired latch
    api/event-stream.ts       the SSE client and the invalidation map
    api/query-client.ts       the query-key vocabulary
    api/schema.d.ts           generated from the server's OpenAPI schema
    components/ui/            the shared primitives (Button, Dialog, Tabs, ...)
    styles/                   Tailwind v4 entry + the OKLCH design tokens
    test/setup.ts             the vitest setup
```

The server-side glue lives in `primer/api/_app_middleware.py`
(`_CONSOLE_CSP`, `_ConsoleStaticFiles`, `_mount_console`,
`_resolve_console_dist_dir`) and is wired by `primer/api/app.py`.

## 5. Data model

Server entities are typed from the generated OpenAPI schema. The client state
is deliberately small: the TanStack Query cache holds server state keyed by
the centralized vocabulary; the Zustand stores hold only UI state (palette
open, open dialogs, theme preference, stream status). The `ApiError` shape is
the client mirror of the ProblemDetails envelope: `type`, `status`, `title`,
`detail`, `requestId` (from `extensions.request_id`), `fieldErrors` (from
`extensions.errors`).

## 6. Lifecycle

Boot: `main.tsx` mounts the app; `App.tsx` wraps the routes in `AuthGate`,
which reads `/v1/auth/status` and renders the unauthenticated states in
order (loading skeleton, unreachable retry, register, login, forced password
rotation, restricted, first-run setup) before any route renders and before
the SSE stream connects. The theme is applied before first paint by
`theme-init.js`, outside the React tree.

Session expiry: the API client's 401 probe fires `primer:session-expired`;
the gate clears the query cache, re-reads auth status, drops back to the
sign-in screen, and toasts why.

Reload: `/console/<any client route>` that is not a static asset is answered
with `index.html` under `no-cache`, so the client-side router renders the
route after a page reload; a genuinely missing asset is a real 404.

## 7. Persistence

The frontend persists no server data. It persists a small set of client
preferences to `localStorage`: the theme choice (light, dark or system),
restored on boot by `theme-init.js` before first paint so there is no theme
flash, and the mobile viewport escape hatch. The query cache dies with the
document; nothing server-side is cached to disk.

## 8. Public surfaces

- `apiFetch(method, path, body?, opts?)` - returns parsed JSON, `null` on
  204, throws `ApiError` on any non-ok response. Resolves bare paths to
  `/v1/*`, sends `credentials: "same-origin"`, honours `opts.signal`, and
  sends a `FormData` body as multipart.
- `ApiError` - the thrown error class; consumers read `status`, `type`,
  `title`, `detail`, `requestId`, `fieldErrors`.
- The SSE stream client - connects to `/v1/events/stream`, reports status,
  and invalidates query keys per event (section 3).
- The UI primitives in `web/src/components/ui/` - `Button`, `Badge`,
  `Banner`, `Checkbox`, `ContextMenu`, `Dialog`, `DropdownMenu`,
  `EmptyState`, `FormField`, `Input`, `Kbd`, `Popover`, `Select`, `Sheet`,
  `Skeleton`, `Switch`, `Tabs`, `Textarea`, `Toast`, `Tooltip`.
- The design tokens in `web/src/styles/tokens.css` - the OKLCH color and
  type scale every surface draws from.

## 9. Internal contracts

- The CSP string is pinned in three places that must agree: the server
  (`_CONSOLE_CSP`), the unit tests, and the gate script. The policy is
  strict by intent; the middleware assigns it directly, never `setdefault`.
- Bundle budget: initial JS under 140 KiB gzipped (hard fail above 145),
  initial CSS under 25 KiB gzipped; the gate reads `web/dist` and fails the
  run above the limits.
- Asset caching contract: `assets/*` (Vite content-hashed files) are served
  `public, max-age=31536000, immutable`; `index.html` and the SPA fallback
  are `no-cache`; other root files (fonts, brand, `theme-init.js`) are
  `public, max-age=3600, must-revalidate`.
- Query keys live in one vocabulary (`web/src/api/query-client.ts`) so
  invalidation has one place to read; a surface that invents its own keys
  breaks the push contract.
- The design tokens are validated by automated WCAG AA contrast tests
  (`web/src/styles/tokens.contrast.test.ts`); adding a text/surface token
  pair extends that manifest.

## 10. Testing patterns

- Unit: Vitest + happy-dom + Testing Library, colocated `*.test.tsx` files
  (`pnpm test`); the client, the event stream, the primitives and the token
  contrast are covered there.
- Mount contract: `tests/api/test_console_mount.py` pins the strict CSP,
  the caching headers, the SPA fallback and the config route against a
  synthetic build directory.
- Gate: `web/scripts/ux-gate.mjs` runs the real-browser matrix (section 3 of
  [ui-console-next](ui-console-next.md)) as the release-quality check.

## 11. Historical decisions

- The legacy foundation was a `window.primerApi` global namespace of
  self-invoking functions with no build step, polled reads (`useResource`)
  and optimistic writes (`useMutation`), and a startup JSX bundler. It was
  retired at the 6B cutover: the typed client keeps the ProblemDetails and
  session-expired contracts verbatim, but server freshness moved from polls
  to the pushed events stream, and the module-scope global state moved into
  the query cache and small Zustand stores.
- The theme bootstrap stayed external (`theme-init.js`) rather than an
  inline script because the strict CSP forbids inline scripts; the legacy
  console needed `unsafe-inline` for exactly this bootstrap.
- `py-mini-racer` survives only for the canvas frame source (`ui/canvas/`,
  checked by `primer/canvas/html_check.py`); the console itself no longer
  transpiles anything at startup.