// A session's messages.jsonl as its route answers for it, for the console tests.

// A line of the model's history: the route counts it, the console draws nothing.
export const HISTORY = { role: "assistant", parts: [] };

export function readLog(lines: readonly unknown[], path: string) {
  const query = new URL(path, "http://log").searchParams;
  const after = query.get("after_seq");
  const all =
    after === null
      ? lines
      : lines.filter(
          (line) => ((line as { seq?: number }).seq ?? 0) > Number(after),
        );
  const limit = Number(query.get("limit") ?? 200);
  const offset = Number(query.get("offset") ?? 0);
  // A tail read counts the offset back from the end.
  const end = query.has("tail")
    ? Math.max(0, all.length - offset)
    : offset + limit;
  const start = query.has("tail") ? Math.max(0, end - limit) : offset;
  return { items: all.slice(start, end), total: all.length };
}
