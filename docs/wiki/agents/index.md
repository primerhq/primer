---
title: "Agents"
summary: "Define, edit, run and hand off agents: prompts, tool grants, model profiles and compaction."
order: 20
---

An agent is a model profile, a prompt and a list of tools. These pages say how to create one, shape its prompt and tools, run it as a subagent and hand a session to another agent. Start with [What an agent is](agents/what-an-agent-is). Before you give an agent tools, read [Tools and grants](agents/tools-and-grants).

## Additional operation reference

The following operations belong to this feature family. The role shown is the minimum role, not a grant of entity access or an approval exemption. Read the linked live argument, result and default-policy facts before a call; owner checks, cookie-only routes and human decision rules still apply. Generated writes can require approval even when an older curated read or operation does not.

| Operation | Use for | Role floor |
|---|---|---|
| [`agents__agent_status`](reference/tools/agents/agent_status) | Validate the agent's external references. | user |
| [`agents__find`](reference/tools/agents/find) | Find Agent with predicate. | user |
| [`agents__get_access`](reference/tools/agents/get_access) | Who Agent is shared with. | user |
| [`agents__put_access`](reference/tools/agents/put_access) | Change who Agent is shared with (owners only). | user |

