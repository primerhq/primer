---
title: "Agent runtimes"
summary: "Admin: run agents on a Claude, ChatGPT or Gemini subscription through the Claude Code, Codex or agy CLI installed and logged in on the worker hosts."
audience: admin
order: 8
tools: [system__create_llm_provider, system__fetch_llm_provider_models, llm_providers__get_llm_provider_runtime_status]
related: [providers/llm, providers/model-profiles]
---
## What it is
An agent runtime is an LLM provider that runs on a locally installed CLI instead of a model server. `claude_code` drives the operator's own logged-in `claude` CLI (Claude Code) on each worker host as the model backend, `codex` drives the operator's own logged-in `codex` CLI (Codex, a ChatGPT plan login) the same way, and `antigravity` drives the operator's signed-in `agy` CLI (Antigravity, 1.5.0 or newer) as a per-step headless model runtime. All three keep primer in control of the model call: primer holds the system prompt, the conversation, the tool catalogue and the execution of every tool call, and the CLI contributes the model call and nothing else. The row is an ordinary [LLM provider](providers/llm): create it, check the host, register [model profiles](providers/model-profiles) for the models you will use, and point agents at the profiles.

## Concepts
- `provider` is `claude_code`, `codex` or `antigravity`. None of the three `config`s carries a credential: `claude_code` has two fields, `binary_path` (default `claude`, resolved on the worker's `PATH`) and `pass_env`; `codex` has three, `binary_path` (default `codex`), `codex_home` (an optional directory holding `auth.json`, defaulting to the worker's `CODEX_HOME` or `~/.codex`) and `pass_env`; `antigravity` has three, `binary_path` (default `agy`, resolved on the worker's `PATH`), `gemini_home` (an optional `.gemini` directory holding the antigravity-cli state, defaulting to `~/.gemini`) and `pass_env`. `pass_env` is the same on all three: names of extra worker variables copied to the child, for example `HTTPS_PROXY` on hosts behind a proxy. A `pass_env` name that starts with `PRIMER_` or contains `KEY`, `TOKEN`, `SECRET`, `PASSWORD` or `DATABASE` is refused, so primer's own secrets cannot reach the child.
- Install the CLI on every host that runs a worker, and log in once, under the user that runs primer: `claude` once for `claude_code`, `codex` (0.171.0 or newer) with `codex login` for `codex`, and a signed-in `agy` (1.5.0 or newer) for `antigravity`. The CLI's own login on the worker host is the credential; primer never stores it in the row. For `codex`, primer stages the home's `auth.json` into each step and syncs a refreshed token back on the way out, so a refresh the CLI performs lands in the operator's home. For `antigravity`, primer stages an isolated `0700` `HOME` per step holding only `.gemini/{oauth_creds.json,google_accounts.json,state.json}` and `.gemini/antigravity-cli/{jetski_state.pbtxt,installation_id,settings.json}` (a planted symlink never leaves the staging), plus a fresh `.gemini/config/mcp_config.json` pointing the CLI's MCP server `p` at Primer's per-step tool bridge (`ToolBridge`); a refreshed `oauth_creds.json` or `jetski_state.pbtxt` is synced back to the operator's home atomically. A worker that lacks the CLI fails the step with an error that names the binary and the host; a CLI that is logged out fails the step with an authentication error.
- Every model step spawns one fresh CLI process, and `max_concurrency` bounds the simultaneous processes, so the load on the operator's plan is bounded. `claude_code` runs one `claude` (about 2.2 s from spawn to the first result per step). `codex` runs one ephemeral `codex app-server` subprocess in an isolated temporary `HOME` and `CODEX_HOME` staged with the operator's `auth.json`: the step cannot see the worker's dotfiles or the real Codex home, and the staging is removed with the process. Codex's built-in system prompt, skills and tools are disabled (the step's model catalog is sanitised to primer's direct tools), so the step runs exclusively with Primer's system prompt, Primer's structured conversation history and Primer's tools. `antigravity` runs one `agy` subprocess in a staged read-only `0500` working directory holding `.agents/agents/primer-step/agent.md` (`excludeDefaultComponents: true`, `inheritCustomizations: true`, `inheritMcp: true`) and `.agents/hooks.json` (a `PreToolUse` deny plus a `PostInvocation` terminate): Antigravity's built-in prompt and built-in tools are excluded, and every Primer tool call is intercepted cleanly inside the CLI, without a second model call. Every tool call returns to primer for execution, with approval gates included.
- On Linux the `antigravity` child is additionally given `XDG_RUNTIME_DIR` and `DBUS_SESSION_BUS_ADDRESS`, forwarded automatically from the worker (or derived from the per-user runtime directory), so `agy` can reach the OS keyring over D-Bus; without a reachable bus the child runs on the staged files alone.
- Model discovery answers with the models the CLI serves: the CLI's aliases `sonnet`, `opus` and `haiku` for `claude_code` (a profile's model name may use an alias or a full model id), the app-server's `model/list` answer for `codex` (each model with its context length where the CLI's model cache carries one), and the `agy models` table for `antigravity` (the ids it lists, without context lengths: the CLI reports none, so set the `context_length` on each [model profile](providers/model-profiles) yourself).
- `claude_code` adds its own text to every request: an identity line, the account email in a reminder, and an environment block. The CLI's login decides whose plan the call runs on.
- `temperature`, `top_p`, `stop` and `max_output_tokens` are ignored on all three (the CLIs expose no control for them). A profile's reasoning level maps to the CLI's effort (`--effort` for `claude` and `agy`, the turn's `effort` for `codex`); on `antigravity`, `reasoning.effort` maps onto `--effort` (`low`, `medium`, `high`, `max`; `minimal` clamps to `low`, `xhigh` to `max`), and `response_format` becomes the `--json-schema` the CLI returns as text.
- On `claude_code` and `antigravity`, a user message that is a known command name (for example `/context`) is never run as a command: the CLI is started with `--disable-slash-commands`, so the step gets the CLI's "isn't available in this environment" reply as a normal answer (no local command, no model call); ordinary text that merely contains a slash (for example `/etc/hosts is wrong`) reaches the model.
- The provider is admin-created and private by default, like every provider. Admins may use it, as may turns started by the operator's channels, webhooks and triggers. Every request through the provider runs on the plan of the CLI login on the worker host, and the plan's terms (for `claude_code`: [legal and compliance](https://code.claude.com/docs/en/legal-and-compliance)) are the provider owner's responsibility.

## How to
1. Install the CLI on every worker host and log in once, as the user that runs primer: `claude` once, `codex` (0.171.0 or newer) with `codex login`, or a signed-in `agy` (1.5.0 or newer).
2. Create the provider row (`provider: "claude_code"`, `"codex"` or `"antigravity"`), naming `binary_path`, any `codex_home` or `gemini_home` and any `pass_env` the hosts need.
3. Check the host: the status answers installed, version, logged in and meets-minimum on the host that serves it.
4. Ask which models it serves: the same check runs, and the answer is the models with the status alongside.
5. Register a model profile per model you will use, and point agents at the profiles: [create and edit an agent](agents/create-and-edit).

## Set up on a runtime at first run
The setup wizard can seed the install on a runtime. Step 1 offers "LLM provider" and "Agent runtime"; the runtime asks only for the CLI path (and `codex_home` for Codex). The connect step is the live host check: closed until the CLI on that host is installed, meets the minimum and is logged in, saying what is missing (for example "not logged in (run `claude` on that host once)"). The check is the model discovery: step 2 lists the models and the finish step creates the default profile. A runtime seeded at first run is a one-person install, so the profile is published like any seed profile.

## Tool calls
### Check the host
`llm_providers__get_llm_provider_runtime_status` checks the CLI on the host that serves the call: `claude --version` and `claude auth status` for a `claude_code` row, `codex --version` and `codex login status` (in a throwaway staged home) for a `codex` row, and `agy --version` plus a bounded `agy models` probe (in a throwaway staged home) for an `antigravity` row. All answer with `{host, installed, version, logged_in, meets_minimum}` and never return account details (the email, the org, the plan). It 404s for a row that is missing or not an agent-runtime provider.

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

```json
{"toolset_id": "system", "tool_name": "create_llm_provider", "arguments": {"entity": {"id": "ag-1", "provider": "antigravity", "config": {"binary_path": "agy", "gemini_home": "/home/worker/.gemini", "pass_env": ["HTTPS_PROXY"]}, "limits": {"max_concurrency": 2}}}}
```

Reference: [`system__create_llm_provider`](reference/tools/system/create_llm_provider)

### Discover the models it serves
`system__fetch_llm_provider_models` probes a stored provider with its own config. For a `claude_code` row it runs the host check and answers with the aliases when it passes. For a `codex` row it runs the host check and then the app-server's `model/list`, and answers with the available models and their context lengths. For an `antigravity` row it runs the host check and then the `agy models` probe, and answers with the model ids and the status alongside (no context lengths: the CLI reports none, so set them on the profiles). The answer always carries the `runtime` status alongside the models.

```json
{"toolset_id": "system", "tool_name": "fetch_llm_provider_models", "arguments": {"provider_id": "codex-1"}}
```

Reference: [`system__fetch_llm_provider_models`](reference/tools/system/fetch_llm_provider_models)

## Gotchas
- The step never checks the CLI's version or login: a missing binary fails it with an error that names the binary and the host, and a logged-out CLI fails it with an authentication error. The minimum version (2.1.322 for `claude`, 0.171.0 for `codex`, 1.5.0 for `agy`, the versions the stream contracts are pinned to) is enforced only by model discovery, which refuses a missing, older or logged-out CLI with a 400 that names the host; the status route refuses nothing and reports the facts (installed, version, logged in, meets the minimum), so it is the way to check a host before a turn does.
- Neither CLI can execute a tool on its own, and `antigravity` intercepts its own: every tool call returns to primer, which executes it, with approval gates included. On `antigravity` the staged `hooks.json` gate denies every call inside the CLI and terminates the step right after a tool batch, so the intercept costs no second model call.
- An interrupted step reports 0 usage; that step is not counted in the recorded token totals.

## Related
[LLM providers](providers/llm), [model profiles](providers/model-profiles).
