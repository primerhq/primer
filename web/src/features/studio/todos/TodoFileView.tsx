// The list a .todo tab opens on, drawn from the editor's own text so that
// unsaved changes show in it.
import { useSessionNames } from "../use-workspace-sessions";
import { parseTodo } from "./todo-format";
import { TodoListView } from "./TodoListView";

const SESSION_LIST = /^todos\/([^/]+)\.todo$/;

export function TodoFileView({
  wid,
  path,
  text,
}: {
  wid: string;
  path: string;
  text: string;
}) {
  const names = useSessionNames(wid, true);
  const list = parseTodo(text);
  const sid = SESSION_LIST.exec(path)?.[1] ?? "";
  // A session's list is headed by the session's name, not by its id.
  const heading = names.get(sid) ?? list.title;
  return (
    <div className="h-full overflow-auto p-4" data-testid="todo-view">
      {heading ? (
        <h2 className="mb-2 break-words text-[15px] font-medium text-text">
          {heading}
        </h2>
      ) : null}
      {list.rows.length > 0 ? (
        <TodoListView list={list} names={names} />
      ) : (
        <p className="text-[13px] text-text-muted">No items in this list.</p>
      )}
    </div>
  );
}
