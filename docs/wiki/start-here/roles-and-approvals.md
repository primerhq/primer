---
title: "Roles and approvals"
summary: "Who may call what: roles, the run's principal, forbidden errors and approval gates."
order: 3
related: [start-here/errors, approvals/policies, agents/tools-and-grants]
---
## What it is
Every agent run is a principal, and every tool names the role it needs. The role decides what the run may touch; the approval gate decides what it may touch at all. The two checks run in order, and only the first can fail fast.

## Concepts
- The three roles, ordered: `restricted` < `user` < `admin`. A tool's `required_role` is a floor: a run clears it when its principal ranks at or above it.
- The run's principal: a turn is ranked as the person whose input started it (the session's creator until someone else's input starts a turn); a call with no initiator ranks as an ordinary `user`. The principal is never an argument: the dispatch layer hands the inner tool the run's own context, so a model cannot pick the caller.
- The session's rank: a turn runs at the rank of the person behind it, so a `user`-role agent cannot start an `admin`-rank session. The controls of a session (a steer, a restart, a cancel, a resume, an answer to `ask_user`, a decision on a gate) do not compare ranks: they need `full` access to the session's workspace ([Sharing and access](start-here/sharing-and-access)).
- The inner role check: a `system__call_tool` to a tool whose floor is above the run's principal is refused with `forbidden` before the approval gate, so a `user`-role run cannot reach an `admin` tool through the door.
- Approval gates: a tool with an enabled approval policy parks the turn; the operator approves or rejects, and only that verdict moves the tool. Every create, update and delete of an agent, a graph or a trigger carries one of these gates, whichever of these doors the call takes: the `crud` tools, the `system` and `trigger` tools that make the same writes (`system__update_agent`, `trigger__create`, the deletes), and `system__call_tool` to any of them, which meets the inner tool's gate. So do the writes that would walk around a gate or run code on the server host: creating, changing or deleting an approval policy (`system__create_tool_approval_policy` and its update and delete), creating or changing a Python or stdio MCP toolset (`system__create_toolset`, `system__update_toolset`; an http or sse MCP toolset is not gated), and a harness install, sync or uninstall (`harness__install`, `harness__sync`, `harness__uninstall`, reached through `system__call_tool`). A gate holds whatever the run's rank: a run an admin started parks like any other, and these gates (the policy, toolset and harness ones) are decided by an admin only, never from a messaging channel. A fresh install ships one gate per such tool (unconditional, except the toolset writes, whose gate is a rule on the body), seeded disabled, and an upgraded install gets the same gates: no tool is approval-gated by default, a call runs until the operator enables its gate (the Approvals page, or `system__update_tool_approval_policy`), and the operator can retune or add gates, so the live answer is the one `system__describe_tool` reports. In a session a call whose gate is on parks for approval; over MCP, where nothing can park, it is refused while its gate is on. The gates bind the calls a model makes: a person acting directly over the REST API is not gated.
- A rejection answers the parked call with an error body that names the refusal, so the model can adapt instead of retrying blindly:

```json
{"rejected": true, "reason": "not now", "tool_name": "crud__create_agent", "arguments": {}}
```

## How to
1. Check the floor before you call: the tool's reference page and `system__describe_tool` both name the role and the live gate.
2. Expect the pause on a gated tool: the turn stops, the operator decides, the turn resumes with the verdict.
3. On a rejection, read the body: the `reason` is the operator's, and the `tool_name` and `arguments` are the call that was refused.

## Gotchas
- `forbidden` is a role refusal, not a gate: no approval prompt fixes a run that ranks below the tool's floor.
- A gated tool called where no one can approve (no session or chat to park on) answers `approval-required`; call it from an agent session or chat instead.
- The door's own role is `user`; what the check compares is the run's principal against the inner tool's floor, never the door's.

## Related
[errors](start-here/errors), [calling tools](start-here/calling-tools), [approval policies](approvals/policies), [tools and grants](agents/tools-and-grants).
