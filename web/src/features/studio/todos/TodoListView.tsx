// The rows of one .todo list, drawn the same way by the panel above the message
// box and by the file tab. Reading only: a list is changed in its file.
import { useState } from "react";
import {
  ChevronRight,
  Circle,
  CircleAlert,
  CircleCheck,
  CircleDot,
  CircleSlash,
} from "lucide-react";
import { cn } from "@/lib/cn";
import { isFinished } from "./todo-format";
import type { TodoList, TodoState } from "./todo-format";

const MARKS: Record<
  TodoState,
  { Icon: typeof Circle; words: string; tone: string }
> = {
  open: { Icon: Circle, words: "Open", tone: "text-text-muted" },
  in_progress: { Icon: CircleDot, words: "In progress", tone: "text-accent" },
  blocked: { Icon: CircleAlert, words: "Blocked", tone: "text-warn" },
  done: { Icon: CircleCheck, words: "Done", tone: "text-success" },
  dropped: { Icon: CircleSlash, words: "Dropped", tone: "text-text-muted" },
};

const MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(" ");

// The person's own day, not UTC: a due date turns red after their midnight.
function todayIso(): string {
  const now = new Date();
  const two = (n: number) => String(n).padStart(2, "0");
  return `${now.getFullYear()}-${two(now.getMonth() + 1)}-${two(now.getDate())}`;
}

function shortDate(iso: string, today: string): string {
  const [year = "", month, day] = iso.split("-");
  const short = `${Number(day)} ${MONTHS[Number(month) - 1]}`;
  return today.startsWith(year) ? short : `${short} ${year}`;
}

// The round brackets of a taken item start with the holder's session id.
function withSessionName(
  detail: string,
  names: ReadonlyMap<string, string>,
): string {
  const id = detail.split(/[\s,]/, 1)[0] ?? "";
  const name = names.get(id);
  return name == null ? detail : `${name}${detail.slice(id.length)}`;
}

export function TodoListView({
  list,
  names,
}: {
  list: TodoList;
  /** Session id to session name. */
  names: ReadonlyMap<string, string>;
}) {
  const [showFinished, setShowFinished] = useState(false);
  const today = todayIso();
  const isDone = (row: TodoList["rows"][number]) =>
    row.kind === "item" && isFinished(row.state);
  const finished = list.rows.filter(isDone);
  const open = list.rows.filter((row) => !isDone(row));

  const draw = (row: TodoList["rows"][number]) => {
    if (row.kind === "stray") {
      return (
        <li key={row.line} className="py-0.5" data-testid="todo-row">
          <p className="break-words font-mono text-[12px] text-text-secondary">
            {row.text}
          </p>
          <p className="text-[12px] text-warn">not in the list format</p>
        </li>
      );
    }
    const { Icon, words, tone } = MARKS[row.state];
    const overdue =
      row.due != null && row.due < today && !isFinished(row.state);
    return (
      <li key={row.line} className="flex gap-2 py-0.5" data-testid="todo-row">
        <span className={cn("mt-[3px] shrink-0", tone)}>
          <Icon aria-hidden="true" size={13} />
          <span className="sr-only">{words}</span>
        </span>
        <div className="min-w-0 flex-1">
          <p className="break-words text-[13px] text-text">
            {row.id != null ? (
              <span className="mr-1.5 font-mono text-[12px] text-text-muted">
                {row.id}
              </span>
            ) : null}
            {row.text}
            {row.high ? (
              <span className="ml-1.5 text-[12px] text-warn">high</span>
            ) : null}
            {row.due != null ? (
              <span
                className={cn(
                  "ml-1.5 text-[12px] tabular-nums",
                  overdue ? "text-danger" : "text-text-muted",
                )}
              >
                due {shortDate(row.due, today)}
                {overdue ? <span className="sr-only">, overdue</span> : null}
              </span>
            ) : null}
          </p>
          {row.detail != null ? (
            <p className="break-words text-[12px] text-text-muted">
              {withSessionName(row.detail, names)}
            </p>
          ) : null}
        </div>
      </li>
    );
  };

  return (
    <>
      <ul>{open.map(draw)}</ul>
      {finished.length > 0 ? (
        <>
          <button
            type="button"
            aria-expanded={showFinished}
            onClick={() => setShowFinished((shown) => !shown)}
            className="flex min-h-[44px] items-center gap-1 text-[12px] text-text-muted hover:text-text sm:min-h-0"
            data-testid="todo-finished"
          >
            <ChevronRight
              aria-hidden="true"
              size={13}
              className={cn(showFinished && "rotate-90")}
            />
            {finished.length} finished
          </button>
          {showFinished ? <ul>{finished.map(draw)}</ul> : null}
        </>
      ) : null}
    </>
  );
}
