// A compact, single-row tool-call card. Never a heavy bordered card-inside-
// card: a subtle surface step, the tool name in mono, a concise argument
// summary, and a status badge. Expanding reveals clean Arguments / Output
// panes with memoized formatting and diff highlighting when the output looks
// like a unified diff.
import { memo, useMemo, useState } from "react";
import { ChevronRight, Wrench } from "lucide-react";
import { Badge } from "@/components/ui";
import { cn } from "@/lib/cn";
import { ElapsedTimer } from "./ElapsedTimer";
import type { ToolItemArgs } from "./session-store";

// A one-line summary of the arguments: a file path or command snippet when
// present, else a compact JSON preview.
function argSummary(args: unknown): string {
  if (args == null) return "";
  if (typeof args === "string") return args;
  if (typeof args === "object" && !Array.isArray(args)) {
    const record = args as Record<string, unknown>;
    for (const key of [
      "path",
      "file_path",
      "file",
      "command",
      "cmd",
      "query",
      "url",
    ]) {
      const v = record[key];
      if (typeof v === "string" && v !== "") return v;
    }
    const text = JSON.stringify(record);
    return text.length > 80 ? `${text.slice(0, 77)}...` : text;
  }
  const text = JSON.stringify(args);
  return text.length > 80 ? `${text.slice(0, 77)}...` : text;
}

// A one-line preview of a result for nameless (orphaned) tool rows, so the
// collapsed bar stays meaningful on its own.
function resultPreview(result: unknown): string {
  if (result == null) return "";
  const text =
    typeof result === "string" ? result.trim() : formatValue(result).trim();
  if (text === "") return "";
  return text.length > 80 ? `${text.slice(0, 77)}...` : text;
}

// Does this output look like a unified diff? (lines starting with +, -, @@)
function looksLikeDiff(output: string): boolean {
  const lines = output.split("\n");
  if (lines.length < 2) return false;
  let diffLines = 0;
  for (const line of lines) {
    if (/^(\+|-|@@)/.test(line)) diffLines += 1;
  }
  return diffLines >= Math.max(2, lines.length * 0.3);
}

function formatValue(value: unknown): string {
  if (value == null) return "";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

function OutputPane({
  output,
  isError,
}: {
  output: unknown;
  isError: boolean;
}) {
  const text = useMemo(() => formatValue(output), [output]);
  if (text === "") {
    return <p className="text-xs text-text-muted">No output yet.</p>;
  }
  const isDiff =
    !isError && typeof output === "string" && looksLikeDiff(output);
  if (isDiff && typeof output === "string") {
    return (
      <pre className="overflow-x-auto whitespace-pre-wrap break-words font-mono text-xs leading-relaxed">
        {output.split("\n").map((line, idx) => {
          const cls = line.startsWith("+")
            ? "text-success"
            : line.startsWith("-")
              ? "text-danger"
              : line.startsWith("@@")
                ? "text-info"
                : undefined;
          return (
            // biome-ignore lint/suspicious/noArrayIndexKey: diff lines of one stable output, never reorder
            <div key={idx} className={cls}>
              {line}
            </div>
          );
        })}
      </pre>
    );
  }
  return (
    <pre className="max-h-64 overflow-x-auto whitespace-pre-wrap break-words font-mono text-xs leading-relaxed">
      {text}
    </pre>
  );
}

export const ToolCallCard = memo(function ToolCallCard({
  item,
}: {
  item: ToolItemArgs;
}) {
  const [open, setOpen] = useState(false);
  // A nameless row is an orphaned tool_result (its tool_call fell outside the
  // fetched window): label it "Tool output" and preview the output instead.
  const name = item.name ?? "Tool output";
  const summary =
    item.name == null ? resultPreview(item.result) : argSummary(item.args);

  const badge =
    item.status === "running" ? (
      <span className="inline-flex items-center gap-2">
        <Badge tone="accent">Running</Badge>
        <ElapsedTimer
          startedAt={item.startedAt}
          active={item.status === "running"}
        />
      </span>
    ) : item.status === "error" ? (
      <Badge tone="danger">Failed</Badge>
    ) : (
      <Badge tone="success">Done</Badge>
    );

  const argsText = useMemo(() => formatValue(item.args), [item.args]);

  return (
    <div className="my-1 rounded-md bg-bg-1">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="flex min-h-[44px] w-full items-center gap-2 px-3 py-2 text-left sm:min-h-0"
      >
        <ChevronRight
          aria-hidden="true"
          size={14}
          className={cn(
            "shrink-0 text-text-muted transition-transform duration-150",
            open && "rotate-90",
          )}
        />
        <Wrench
          aria-hidden="true"
          size={14}
          className="shrink-0 text-text-muted"
        />
        <span className="shrink-0 font-mono text-[13px] font-medium text-text">
          {name}
        </span>
        {summary !== "" ? (
          <span className="min-w-0 flex-1 truncate font-mono text-xs text-text-muted">
            {summary}
          </span>
        ) : (
          <span className="flex-1" />
        )}
        <span className="shrink-0">{badge}</span>
      </button>
      {open ? (
        <div className="border-t border-border-subtle px-3 py-2">
          <p className="mb-1 text-xs font-medium text-text-muted">Arguments</p>
          <pre className="max-h-48 overflow-x-auto whitespace-pre-wrap break-words font-mono text-xs leading-relaxed">
            {argsText === "" ? "(none)" : argsText}
          </pre>
          <p className="mb-1 mt-3 text-xs font-medium text-text-muted">
            Output
          </p>
          <OutputPane output={item.result} isError={item.isError} />
        </div>
      ) : null}
    </div>
  );
});
