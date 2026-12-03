---
title: "User entry point"
summary: "Where a user starts: sessions, workspaces, collections, finding tools and the core kit."
order: 6
related: [start-here/the-core-kit, sessions, workspaces, knowledge/collections, toolsets/list-and-describe-tools]
---

## What it is

The wiki entry point the Primer prompt names for every non-admin run (the no-identity fallback reads it too). It is a short map, not a page of facts: each route below lands on the page that owns the detail, and the generated pages under `reference/` stay authoritative for the live schemas.

## Concepts

- Sessions are the runs of agents and graphs inside a workspace: [sessions](sessions) is the section index; starting, observing and controlling a session live there.
- Workspaces hold the files and the git state a session works on: [workspaces](workspaces); the prime workspace is the install's default (`workspaces/prime`).
- Collections hold documents and their search index: [collections](knowledge/collections).
- Finding tools: `system__search_tools` from a few words, then `system__describe_tool` before the call: [list and describe tools](toolsets/list-and-describe-tools).
- The core kit is the five tools every seeded agent carries: [the core kit](start-here/the-core-kit).

## Gotchas

- A wiki path is a slug path (`sessions`), not the file's `.md` and not a URL.
- This page routes; the limits, error types and worked calls live on the linked pages and the generated `reference/` pages.

## Related

[the core kit](start-here/the-core-kit), [sessions](sessions), [workspaces](workspaces), [collections](knowledge/collections), [list and describe tools](toolsets/list-and-describe-tools).
