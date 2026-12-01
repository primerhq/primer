---
title: "Agent runtimes"
summary: "Admin: run agents on a Claude or ChatGPT subscription through the Claude Code or Codex CLI installed and logged in on the worker hosts."
audience: admin
order: 8
tools: [system__create_llm_provider, system__fetch_llm_provider_models, llm_providers__get_llm_provider_runtime_status]
related: [providers/llm, providers/model-profiles]
---
## What it is
An agent runtime is an LLM provider that runs on a locally installed CLI instead of a model server. `claude_code` drives the operator's own logged-in `claude` CLI (Claude Code) on each worker host as the model backend, and `codex` drives the operator's own logged-in `codex` CLI (Codex, a ChatGPT plan login) the same way. Both keep primer in control of the model call: primer holds the system prompt, the conversation, the tool catalogue and the execution of every tool call, and the CLI contributes the model call and nothing else. The row is an ordinary [LLM provider](providers/llm): create it, check the host, register [model profiles](providers/model-profiles) for the models you will use, and point agents at the profiles.

## Concepts
- `provider` is `claude_code` or `codex`. Neither `config` carries a credential: `claude_code` has two fields, `binary_path` (default `claude`, resolved on the worker's `PATH`) and `pass_env`; `codex` has three, `binary_path` (default `codex`), `codex_home` (an optional directory holding `auth.json`, defaulting to the worker's `CODEX_HOME` or `~/.codex`) and `pass_env`. `pass_env` is the same on both: names of extra worker variables copied to the child, for example `HTTPS_PROXY` on hosts behind a proxy. A `pass_env` name that starts with `PRIMER_` or contains `KEY`, `TOKEN`, `SECRET`, `PASSWORD` or `DATABASE` is refused, so primer's own secrets cannot reach the child.
- Install the CLI on every host that runs a worker, and log in once, under the user that runs primer: `claude` once for `claude_code`, and `codex` (0.171.0 or newer) with `codex login` for `codex`, into the `codex_home` if the row names one. The CLI's own login on the worker host is the credential; primer never stores it in the row. For `codex`, primer stages the home's `auth.json` into each step and syncs a refreshed token back on the way out, so a refresh the CLI performs lands in the operator's home. A worker that lacks the CLI fails the step with an error that names the binary and the host; a CLI that is logged out fails the step with an authentication error.
- Every model step spawns one fresh CLI process, and `max_concurrency` bounds the simultaneous processes, so the load on the operator's plan is bounded. `claude_code` runs one `claude` (about 2.2 s from spawn to the first result per step). `codex` runs one ephemeral `codex app-server` subprocess in an isolated temporary `HOME` and `CODEX_HOME` staged with the operator's `auth.json`: the step cannot see the worker's dotfiles or the real Codex home, and the staging is removed with the process. Codex's built-in system prompt, skills and tools are disabled (the step's model catalog is sanitised to primer's direct tools), so the step runs exclusively with Primer's system prompt, Primer's structured conversation history and Primer's tools; every tool call returns to primer for execution, with approval gates included.
- Model discovery answers with the models the CLI serves: the CLI's aliases `sonnet`, `opus` and `haiku` for `claude_code` (a profile's model name may use an alias or a full model id), and the app-server's `model/list` answer for `codex` (each model with its context length where the CLI's model cache carries one). Set the context length on the [model profile](providers/model-profiles).
- `claude_code` adds its own text to every request: an identity line, the account email in a reminder, and an environment block. The CLI's login decides whose plan the call runs on.
- `temperature`, `top_p`, `stop` and `max_output_tokens` are ignored on both (the CLIs expose no control for them). A profile's reasoning level maps to the CLI's effort (`--effort` for `claude`, the turn's `effort` for `codex`), and `response_format` becomes a JSON schema the CLI returns as text.
- On `claude_code`, a user message that is a known command name (for example `/context`) is never run as a command: the CLI is started with `--disable-slash-commands`, so the step gets the CLI's "isn't available in this environment" reply as a normal answer (no local command, no model call); ordinary text that merely contains a slash (for example `/etc/hosts is wrong`) reaches the model.
- The provider is admin-created and private by default, like every provider. Admins may use it, as may turns started by the operator's channels, webhooks and triggers. Every request through the provider runs on the plan of the CLI login on the worker host, and the plan's terms (for `claude_code`: [legal and compliance](https://code.claude.com/docs/en/legal-and-compliance)) are the provider owner's responsibility.

## How to
1. Install the CLI on every worker host and log in once, as the user that runs primer: `claude` once, or `codex` (0.171.0 or newer) with `codex login`.
2. Create the provider row (`provider: "claude_code"` or `provider: "codex"`), naming `binary_path`, any `codex_home` and any `pass_env` the hosts need.
3. Check the host: the status answers installed, version, logged in and meets-minimum on the host that serves it.
4. Ask which models it serves: the same check runs, and the answer is the models with the status alongside.
5. Register a model profile per model you will use, and point agents at the profiles: [create and edit an agent](agents/create-and-edit).

## Set up on a runtime at first run
The setup wizard can seed the install on a runtime. Step 1 offers "LLM provider" and "Agent runtime"; the runtime asks only for the CLI path (and `codex_home` for Codex). The connect step is the live host check: closed until the CLI on that host is installed, meets the minimum and is logged in, saying what is missing (for example "not logged in (run `claude` on that host once)"). The check is the model discovery: step 2 lists the models and the finish step creates the default profile. A runtime seeded at first run is a one-person install, so the profile is published like any seed profile.

## Tool calls
### Check the host
`llm_providers__get_llm_provider_runtime_status` checks the CLI on the host that serves the call: `claude --version` and `claude auth status` for a `claude_code` row, `codex --version` and `codex login status` (in a throwaway staged home) for a `codex` row. Both answer with `{host, installed, version, logged_in, meets_minimum}` and never return account details (the email, the org, the plan). It 404s for a row that is missing or not an agent-runtime provider.

```json
{"toolset_id": "llm_providers", "tool_name": "get_llm_provider_runtime_status", "arguments": {"provider_id": "claude-1"}}
```

Reference: [`llm_providers__get_llm_provider_runtime_status`](reference/tools/llm_providers/get_llm_provider_runtime_status)

### Create the provider
`system__create_llm_provider` registers the runtime; the [LLM providers](providers/llm) page shows the rest of the lifecycle.

```json
{"toolset_id": "system", "tool_name": "create_llm_provider", "arguments": {"entity": {"id": "claude-1", "provider": "claude_code", "config": {"binary_path": "claude", "pass_env": ["HTTPS_PROXY"]}, "limits": {"max_concurrency": 2}}}}
```

```json
{"toolset_id": "system", "tool_name": "create_llm_provider", "arguments": {"entity": {"id": "codex-1", "provider": "codex", "config": {"binary_path": "codex", "codex_home": "/home/worker/.codex", "pass_env": ["HTTPS_PROXY"]}, "limits": {"max_concurrency": 2}}}}
```

Reference: [`system__create_llm_provider`](reference/tools/system/create_llm_provider)

### Discover the models it serves
`system__fetch_llm_provider_models` probes a stored provider with its own config. For a `claude_code` row it runs the host check and answers with the aliases when it passes. For a `codex` row it runs the host check and then the app-server's `model/list`, and answers with the available models and their context lengths. The answer always carries the `runtime` status alongside the models.

```json
{"toolset_id": "system", "tool_name": "fetch_llm_provider_models", "arguments": {"provider_id": "codex-1"}}
```

Reference: [`system__fetch_llm_provider_models`](reference/tools/system/fetch_llm_provider_models)

## Gotchas
- The step never checks the CLI's version or login: a missing binary fails it with an error that names the binary and the host, and a logged-out CLI fails it with an authentication error. The minimum version (2.1.322 for `claude`, 0.171.0 for `codex`, the versions the stream contract is pinned to) is enforced only by model discovery, which refuses a missing, older or logged-out CLI with a 400 that names the host; the status route refuses nothing and reports the facts (installed, version, logged in, meets the minimum), so it is the way to check a host before a turn does.
- Neither CLI can execute a tool on its own: every tool call returns to primer, which executes it, with approval gates included.
- An interrupted step reports 0 usage; that step is not counted in the recorded token totals.

## Related
[LLM providers](providers/llm), [model profiles](providers/model-profiles).
