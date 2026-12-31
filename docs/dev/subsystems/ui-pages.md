# UI Pages

## 1. Purpose

This doc describes the pages and surfaces of the operator console: the app
shell (the chrome every area shares), the three areas (`/studio`,
`/platform`, `/system`), the command palette, the dialogs, and the mobile
adaptation. The shared substrate they build on (the HTTP client, the event
stream, the tokens, the primitives) is [ui-foundation](ui-foundation.md);
the console as a served product (the mount, the CSP, the quality gate, the
packaging) is [ui-console-next](ui-console-next.md).

Every surface is a route of one SPA under the `/console` basename; there is
no page router beyond `react-router-dom`, and no overlay state machine: the
URL is the address.

## 2. Conceptual model

One shell, three areas, one gate. `App.tsx` wraps every route in `AuthGate`
(`web/src/features/auth/`), which owns the ordering of the unauthenticated
states and hands over the shell only when the install is ready. The shell
(`web/src/features/shell/`) is the chrome: the activity rail, the topbar,
the workspace switcher, the section switcher, the account corner, and the
mobile bottom navigation. The three areas are route groups:

- `/studio/*` - session workspaces: the tree of each workspace's sessions (a
  session started by another sits under it, to any depth), the session document
  (transcript, composer, approvals), tabs, panels, canvas, terminal, viewers.
- `/platform/*` - the management area: providers, agents, graphs, profiles,
  channels, triggers, web settings, stored files, artifacts, approvals, secrets, and the capability
  banners; one page per entity kind over a shared list/CRUD kit.
- `/system/*` - dashboard, users, activity, API keys, internal collections,
  MCP, SSO, self-repair, trusted sites, profile.

The command palette (`web/src/features/palette/`) is the keyboard surface:
`Ctrl+K` / `Cmd+K` opens it over whatever area is mounted; its verbs cover
navigation, sessions, theme and the global actions.

## 3. Architecture patterns implemented

- **The URL is the address.** Areas and routes are real paths under the
  `/console` basename; a reload of any route is answered with `index.html`
  and the client-side router renders it (section 6 of
  [ui-console-next](ui-console-next.md)).
- **The gate wraps the routes.** The auth gate, the setup wizard and the
  dialogs live inside the gate: mounted outside it they would fire their
  first reads before login and the palette would open over the login and
  setup screens. The toast host stays outside so login and session-expired
  toasts remain visible.
- **Shared list kit.** The platform pages are built on one kit
  (`web/src/features/platform/shared/`): `EntityListPage`, the entity page
  hook, the delete and bulk-delete hooks, the confirm dialog, the key-value
  editor and the capability banner. A new entity kind adds a page over the
  kit, not a new list implementation.
- **An edit sends the whole row.** The CRUD `PUT` replaces the row, so an
  edit form saves through `useEditRow`: the body is the stored row with only
  what the person changed laid over it. The row is read again at save time; if
  it is gone or changed, nothing is written and the form keeps what was typed.
  Changing the kind of a row or of a part of it drops the old kind's settings.
- **Lazy by area.** The heavy viewers (terminal, graph editor, code editors,
  canvas) and the dialogs are lazy chunks; the first paint carries the shell.
- **Mobile is one bundle.** Below the `md` band the desktop rail yields to a
  bottom navigation bar (`MobileBottomNav`), loaded on demand; the same
  routes render in a phone-adapted layout, not a second app.

## 4. Code layout

```
web/src/features/
  auth/        AuthGate, the gate screens, the setup wizard, useAuth
  shell/       ActivityBar, Topbar, WorkspaceSwitcher, SectionSwitcher,
               AccountCorner, MobileBottomNav, ThemeSwitcher,
               useGlobalShortcuts
  studio/      StudioLayout, StudioLeftRail, StudioRightPanel, the session
               document (session/), tabs (tabs/), canvas (canvas/),
               terminal (terminal/), viewers (viewers/), the create
               dialogs, the files and audit panels
  platform/    PlatformShell plus the three groups: intelligence
               (providers, agents, graphs, profiles), connections (channels,
               triggers, web settings), governance (approvals, secrets),
               and the shared kit (capabilities, EntityListPage, hooks)
  system/      Dashboard, Users, Activity, ApiKeys, InternalCollections,
               Mcp, Sso, SelfRepair, Profile, SystemShell
  palette/     CommandPalette
```

## 5. Data model

No client-persisted page data. Server state lives in the TanStack Query
cache under the centralized query-key vocabulary (`web/src/api/query-client.ts`);
pages read it through hooks and write through mutations that invalidate the
affected keys. The pushed events stream (`web/src/api/event-stream.ts`)
repaints the screens that hold the changed rows. UI state (which tabs are
open, which dialogs are mounted) lives in the small Zustand stores
(`web/src/lib/ui-stores.ts`, `web/src/stores/preferences.ts`).

## 6. Lifecycle

Area navigation is a client-side route change: the shell stays mounted, the
area renders, and the router keeps the area (no silent bounce). A session
opened in the studio renders the session document with its transcript,
composer and approvals; the approvals and the transcript refresh from the
pushed events stream, not from timers. The setup wizard and the gate screens
replace the whole app until the install is ready; an admin may skip the
wizard into the shell and finish setup later (a System-area task).

The composer is one card with the context line on its top edge: how full the
model's window is after the session's own newest call (after a summary, what it
left), with marks at `soft_compaction_at` and `compaction_at`
([compaction](compaction.md)). The agent and model popover is the pill inside
the card; a graph session has the pill and no line.

## 7. Persistence

Pages persist nothing server-side beyond the entities themselves. Dialogs
live in the UI stores and die with the document; open tabs, the theme
preference and the mobile viewport escape hatch persist in `localStorage`
(see [ui-foundation](ui-foundation.md) section 7).

Unsaved work in the studio (an edited file's buffer, a session's unsent
message and attachments) is held in memory by
`web/src/features/studio/drafts.ts`. It survives a tab switch, closing the
last tab of an unsaved file asks first, the browser asks before the page is
left while a file is unsaved, and a reload drops it.

A save that the server refuses because the file changed on disk shows a
banner with two ways out: Reload takes the version on disk and drops the
edits, and saving again replaces the version on disk. A send clears only what
it sent, so text typed or a file attached meanwhile stays in the box.

## 8. Public surfaces

- The three area routes: `/studio/*`, `/platform/*`, `/system/*`, each with
  its own chrome and its own lazy screens.
- The command palette: `Ctrl+K` / `Cmd+K`; verbs for navigation, sessions,
  theme and the global actions.
- The create dialogs (session, workspace) and the confirm dialog, both
  reachable from the keyboard.
- The mobile bottom navigation below the `md` band.
- The account corner: the profile link, the theme switcher, log out, sign
  out everywhere.

## 9. Internal contracts

- Every platform list page is built on `EntityListPage` and the entity page
  hook; a page that hand-rolls its own list, pager or delete flow breaks the
  kit contract (one pagination shape, one delete confirmation, one bulk
  path).
- The capability banner (`CapabilityBanner.tsx`) maps provider types to the
  packaging extras they need; `tests/docs/test_console_capability_hints.py`
  fails when that map names an extra that does not exist.
- Global shortcuts are registered in one place (`useGlobalShortcuts`); an
  area that binds its own keys gates on the area so the bindings do not
  collide.
- The quality gate (`web/scripts/ux-gate.mjs`) walks the area routes and
  checks rendering, touch targets, font sizes and axe-core AA; a surface
  that breaks any of those fails the gate.

## 10. Testing patterns

- Unit: Vitest + Testing Library, colocated `*.test.tsx` files; the auth
  gate, the palette, the primitive behaviors and the platform kit are
  covered there.
- Live smoke: `tests/ui_e2e/test_console_smoke.py` loads the SPA against a
  live server and checks the three areas and the palette (gated on
  `PRIMER_RUN_UI_E2E=1`).
- Gate: `pnpm ux:gate` is the real-browser release-quality check (section 9
  of [ui-console-next](ui-console-next.md)).

## 11. Historical decisions

- The legacy console had one URL grammar owned by the shell and every
  management surface was an overlay within it, with a router shim translating
  `navigate(path)` calls into opening overlays. The cutover replaced that
  with real routes: the URL is the address, and a reload renders the route.
- The legacy console's mobile support was a viewport branch inside one
  bundle that swapped the desktop frame for a phone shell. The console keeps
  the one-bundle discipline but the mobile surface is the bottom navigation
  over the same routes, not a second shell.
- The platform pages were re-hosted page components during the strangler
  window; the cutover rebuilt them on the shared list kit over the query
  cache, and the legacy page components were deleted with `ui/`.