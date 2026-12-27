// The box above the message box: the workspace's to-do list and the session's
// own, read from their files. It changes nothing; a title opens its file.
import { useCallback, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { ChevronDown } from "lucide-react";
import { apiGet } from "@/api/client";
import { UNANNOUNCED_POLL_MS } from "@/api/event-stream";
import { queryKeys } from "@/api/query-client";
import type { WorkspaceTodos } from "@/api/types";
import { cn } from "@/lib/cn";
import { usePreferences } from "@/stores/preferences";
import type { TodoListKind } from "@/stores/preferences";
import { useSessionNames } from "../use-workspace-sessions";
import { isFinished, parseTodo } from "./todo-format";
import type { TodoList } from "./todo-format";
import { TodoListView } from "./TodoListView";
import { useToolResultRefresh } from "./use-tool-result-refresh";

// Below this width of its own the panel starts folded, so that the
// conversation stays readable on a phone or in half a split. It is the 640 px
// at which the cards stand side by side, and the padding around them.
const NARROW_PX = 672;

const TITLES: Record<TodoListKind, string> = {
  workspace: "Workspace",
  session: "This session",
};

interface Card {
  kind: TodoListKind;
  path: string;
  /** Null when the file is too large to be sent. */
  list: TodoList | null;
}

// No card for a missing file, a list without rows, or an answer without them.
function cardsOf(data: WorkspaceTodos | undefined): Card[] {
  return (["workspace", "session"] as const).flatMap((kind) => {
    const file = data?.[kind];
    if (file == null) return [];
    const list = file.content == null ? null : parseTodo(file.content);
    return list?.rows.length === 0 ? [] : [{ kind, path: file.path, list }];
  });
}

export function TodoPanel({ wid, sid }: { wid: string; sid: string }) {
  const navigate = useNavigate();
  const folded = usePreferences((s) => s.todoFolded);
  const setFolded = usePreferences((s) => s.setTodoFolded);
  const [narrow, setNarrow] = useState(false);
  // Measured when the panel is first drawn. A width of 0 counts as wide.
  const measure = useCallback((el: HTMLDivElement | null) => {
    if (el != null) {
      setNarrow(el.clientWidth > 0 && el.clientWidth < NARROW_PX);
    }
  }, []);

  // Never "fresh": a session shown again reads what its agents did meanwhile.
  const query = useQuery({
    queryKey: queryKeys.todos(wid, sid),
    queryFn: ({ signal }) =>
      apiGet<WorkspaceTodos>(
        `/workspaces/${encodeURIComponent(wid)}/todos?session_id=${encodeURIComponent(sid)}`,
        { signal },
      ),
    refetchInterval: UNANNOUNCED_POLL_MS,
    staleTime: 0,
  });
  useToolResultRefresh(wid, () => void query.refetch());

  const cards = useMemo(() => cardsOf(query.data), [query.data]);
  const names = useSessionNames(wid, cards.length > 0);
  if (cards.length === 0) return null;

  return (
    <div
      ref={measure}
      className="@container max-h-[40vh] shrink-0 overflow-y-auto border-t border-border-subtle px-4 py-2"
      data-testid="todo-panel"
    >
      <div className="flex flex-col gap-2 @min-[640px]:flex-row @min-[640px]:items-start">
        {cards.map(({ kind, path, list }) => {
          const title = TITLES[kind];
          const shut = folded[kind] ?? narrow;
          const items = list?.rows.filter((row) => row.kind === "item") ?? [];
          const done = items.filter((row) => isFinished(row.state)).length;
          const openFile = () =>
            navigate(`/studio/w/${encodeURIComponent(wid)}/files/${path}`);
          return (
            <div
              key={path}
              className="min-w-0 rounded-md border border-border-subtle bg-bg-1 @min-[640px]:flex-1"
              data-testid={`todo-card:${kind}`}
            >
              <div className="flex items-center gap-2 px-2 py-1">
                <button
                  type="button"
                  onClick={openFile}
                  aria-label={`${title}: open ${path}`}
                  className="min-h-[44px] min-w-0 truncate text-[13px] font-medium text-text hover:underline sm:min-h-0"
                >
                  {title}
                </button>
                {list != null ? (
                  <span className="shrink-0 text-[12px] tabular-nums text-text-muted">
                    {done} of {items.length} done
                  </span>
                ) : null}
                <span className="flex-1" />
                <button
                  type="button"
                  aria-expanded={!shut}
                  aria-label={`${title} list`}
                  onClick={() => setFolded(kind, !shut)}
                  className="min-h-[44px] shrink-0 rounded-md px-2 text-text-muted hover:bg-bg-hover sm:min-h-0 sm:py-1"
                >
                  <ChevronDown
                    aria-hidden="true"
                    size={14}
                    className={cn(shut && "-rotate-90")}
                  />
                </button>
              </div>
              {shut ? null : (
                <section
                  aria-label={`${title} to-do items`}
                  // biome-ignore lint/a11y/noNoninteractiveTabindex: a list that scrolls must be reachable by keyboard
                  tabIndex={0}
                  className="max-h-[160px] overflow-y-auto border-t border-border-subtle px-2 py-1"
                >
                  {list != null ? (
                    <TodoListView list={list} names={names} />
                  ) : (
                    <p className="text-[13px] text-text-secondary">
                      Too large to show here.{" "}
                      <button
                        type="button"
                        onClick={openFile}
                        className="text-accent hover:underline"
                      >
                        Open the file
                      </button>
                    </p>
                  )}
                </section>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
