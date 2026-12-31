<div align="center">

# Primer

The self-hosted operating system for AI agents.

For long-horizon, always-on work. Agents run as sessions in real workspaces, wait on people and events, and pick up where they left off, for hours, days or indefinitely. On the models you choose, on your own machines.

[![ci](https://img.shields.io/github/actions/workflow/status/primerhq/primer/ci.yml?branch=main&label=ci)](https://github.com/primerhq/primer/actions/workflows/ci.yml)
[![release](https://img.shields.io/github/v/release/primerhq/primer?label=release)](https://github.com/primerhq/primer/releases)

[primerhq.github.io](https://primerhq.github.io)

</div>

## Three stories

![Set it once. It keeps working. Ask for a daily digest, the agent builds the sessions and the trigger, and the digest arrives.](https://raw.githubusercontent.com/primerhq/primer/main/docs/assets/story-a.gif)

**Set it once. It keeps working.** Ask the primer agent for a daily GitHub digest and it builds the sessions and the daily trigger. Every fire starts a fresh session and the digest arrives as its final answer. A real run, sped up.

![Two agents argue. You get the answer. A researcher and a critic argue over the nightly report until the critic approves.](https://raw.githubusercontent.com/primerhq/primer/main/docs/assets/story-b.gif)

**Two agents argue. You get the answer.** Ask for a nightly research report and the agent builds a researcher and a critic on a nightly cron. It tests the pair with a planted false claim, and the critic catches it. The report the critic approves is the session's final answer. A real run, cut and sped up.

![Every session in one view. Three child sessions work at once, each in its own colour, and the main session answers with a chart.](https://raw.githubusercontent.com/primerhq/primer/main/docs/assets/story-c.gif)

**Every session in one view.** Ask for a comparison and the agent starts three child sessions at once. Multiplexed Chat shows them all together, each with its own colour and id, and what you type goes to the main session. Its answer is a chart, a pick and two replies you can press. A real run, cut and sped up. The view, the chart and the reply buttons came after 1.0.4.

## Running in five minutes

1. Start Primer with Docker. The named volume at `/app/data` keeps the database and the work inside it across container restarts.

   ```
   docker run -d --name primer -p 8000:8000 -v primer-data:/app/data ghcr.io/primerhq/primer:latest
   ```

2. Open the console at `http://127.0.0.1:8000/console/` and register the first user, who becomes the admin. The setup wizard creates a model provider and a model profile.

3. Tell the primer agent what you want done, in plain language. The agent builds the sessions, triggers and graphs the work needs, and the work keeps running after you close the console.

## Why it is an operating system

**Work that outlives a chat.** Sessions park and resume, scheduled, delayed, webhook and channel triggers start them, and event waits keep a session waiting on a person or a source.

![The primer agent's session with its build summary in the console](https://raw.githubusercontent.com/primerhq/primer/main/docs/assets/pillar-sessions.webp)

**Any model, kept in its lane.** Providers for Anthropic, OpenAI-compatible, Gemini, Ollama, OpenRouter and subscription logins, with lean context and compaction so small models do real work.

![The form for a new model provider, with the list of backends open](https://raw.githubusercontent.com/primerhq/primer/main/docs/assets/pillar-models.webp)

**Knowledge agents can use.** Collections, the wiki, runbooks, git-backed collections and semantic search, read and written by the agents.

![The platform wiki open in Collections, with its page tree](https://raw.githubusercontent.com/primerhq/primer/main/docs/assets/pillar-knowledge.webp)

**People in the loop.** The console and the canvas, questions and approvals, and Stop waiting, so a person decides when the work needs one.

![The agent asking a question with Monday and Friday choices](https://raw.githubusercontent.com/primerhq/primer/main/docs/assets/pillar-people.webp)

## Docs

- [Get started](https://primerhq.github.io/docs/quickstart/)
- [Guides](https://primerhq.github.io/docs/guides/scheduled-work/)
- [Run in production](https://primerhq.github.io/docs/production/setup/)
- [Reference](https://primerhq.github.io/docs/reference/)

## Contributing

See [CONTRIBUTING.md](https://github.com/primerhq/primer/blob/main/CONTRIBUTING.md).

## Security

Report vulnerabilities through the policy in [SECURITY.md](https://github.com/primerhq/primer/blob/main/SECURITY.md).

## License

MIT + NO CLAUDE License (MITNC-1.0), see [LICENSE](https://github.com/primerhq/primer/blob/main/LICENSE).
