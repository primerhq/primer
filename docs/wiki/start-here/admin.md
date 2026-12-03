---
title: "Admin entry point"
summary: "Where an admin starts: the user map plus providers, agents, access, accounts and runbooks."
order: 7
audience: admin
related: [start-here/user, providers, agents, start-here/sharing-and-access, start-here/accounts-and-tokens, runbooks]
---

## What it is

The wiki entry point the Primer prompt names for admin runs. It starts from the user map and adds the admin surfaces: the pages a non-admin never needs are linked here, and the operational how-tos live under `runbooks`.

## Concepts

- Everything on the [user entry point](start-here/user) applies first: sessions, workspaces, collections, finding tools and the core kit.
- Providers are what agents run on: the LLM, embedding, cross-encoder, vector-store, storage and web backends: [providers](providers).
- Agents are the platform's working units: prompts, tool grants and model profiles: [agents](agents).
- Sharing and access decide who may read and write each entity: [sharing and access](start-here/sharing-and-access).
- Accounts, API tokens and sign-in: [accounts and tokens](start-here/accounts-and-tokens).
- Operational how-tos (configure a provider, create an agent, manage a workspace): [runbooks](runbooks).

## Gotchas

- Admin rank grants account and provider management, not entity access: sharing is a separate decision (see [sharing and access](start-here/sharing-and-access)).
- A runbook is a recipe: read its prerequisites before its steps, and run its verify step when done.

## Related

[the user entry point](start-here/user), [providers](providers), [agents](agents), [sharing and access](start-here/sharing-and-access), [accounts and tokens](start-here/accounts-and-tokens), [runbooks](runbooks).
