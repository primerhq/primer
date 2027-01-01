const CALLS: Array<[string, string]> = [
  [
    "ctx.agents.invoke(agent, input)",
    "Runs the agent and returns its answer as text",
  ],
  ["ctx.collections.search(collection, query, limit=20)", "The passages found"],
  ["ctx.collections.read(collection, path)", "The text of a document"],
  [
    "ctx.collections.write(collection, path, text)",
    "Creates or replaces a document",
  ],
  [
    'ctx.collections.list(collection, folder="")',
    "The documents below a folder",
  ],
  [
    "ctx.files.read(path), ctx.files.write(path, text)",
    "A file of the workspace the tool runs in",
  ],
  ["ctx.files.list(path)", "The files in a folder of that workspace"],
  [
    'ctx.tools.call("web__web_search", query="...")',
    "Any other tool, by its full name",
  ],
];

const EXAMPLE = `@primer_tool(timeout_seconds=60)
def weekly_report(team: str, ctx) -> str:
    """Write the weekly report of a team.

    Use when someone asks for the weekly report of a team.

    Args:
        team: The name of the team.
    """
    notes = ctx.collections.search("team-notes", team, limit=5)
    report = ctx.agents.invoke("report-writer", f"Write the report of {team} from: {notes}")
    ctx.files.write(f"reports/{team}.md", report)
    return report`;

export function PythonToolHelp() {
  return (
    <details className="mt-2">
      <summary className="cursor-pointer text-[13px] text-text-secondary">
        What the code can call
      </summary>
      <div className="mt-2 flex flex-col gap-3">
        <p className="text-[13px] leading-relaxed text-text-secondary">
          A tool with a parameter named ctx can use primer as the person it runs
          for. A call waits and returns its result. One that fails raises
          PrimerError, with a type and a message.
        </p>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-[13px]">
            <thead>
              <tr className="text-text-muted">
                <th className="pb-2 font-medium">Call</th>
                <th className="pb-2 font-medium">What it does</th>
              </tr>
            </thead>
            <tbody>
              {CALLS.map(([call, what]) => (
                <tr key={call} className="border-t border-border-subtle">
                  <td className="py-2 pr-4">
                    <code className="font-mono text-[12px] text-text">
                      {call}
                    </code>
                  </td>
                  <td className="py-2 text-text">{what}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p className="text-[13px] leading-relaxed text-text-secondary">
          The time limit counts the tool's own work, not the time primer needs.
          A tool that waits, or needs an approval, cannot be called from here.
          The code can open connections with urllib or http.client, to public
          addresses and to the internal ones an admin allowed.
        </p>
        <div className="overflow-x-auto">
          <pre className="rounded-md border border-border-subtle bg-bg-1 p-3 font-mono text-[13px] text-text-secondary">
            {EXAMPLE}
          </pre>
        </div>
      </div>
    </details>
  );
}
