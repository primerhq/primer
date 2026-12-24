import { useRef } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, apiGet, apiPut } from "@/api/client";

// The server's PUT replaces the whole row, so an edit has to send the whole row.
// A form shows only some of it: the body is the stored row with what the person
// CHANGED laid over it, and everything else exactly as the server served it.

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Equality as the wire sees it: key order and `undefined` members do not count. */
function same(a: unknown, b: unknown): boolean {
  const text = (value: unknown) =>
    JSON.stringify(value, (_, member) =>
      isRecord(member)
        ? Object.fromEntries(Object.entries(member).sort())
        : member,
    );
  return text(a) === text(b);
}

// The members that say which kind of thing an object is.
const KIND_KEYS = ["kind", "provider", "provider_type", "transport", "type"];

/**
 * `row` with the difference between `base` (the form as it was filled from the
 * row) and `mine` (the form now) applied. Objects are compared member by member,
 * so a nested setting the form does not show survives an edit beside it; a list
 * is replaced whole. A member the form sent before and no longer sends is removed.
 * Settings do not survive a change of the kind they belong to.
 */
function overlayChanges(row: unknown, base: unknown, mine: unknown): unknown {
  if (same(base, mine)) return row;
  if (!isRecord(row) || !isRecord(base) || !isRecord(mine)) return mine;
  const picked = (key: string) => !same(base[key], mine[key]);
  // These name the kind from inside the settings; the others name it beside them.
  if (picked("kind") || picked("type")) return mine;
  const remade = KIND_KEYS.some(picked);
  const keys = new Set([
    ...Object.keys(row),
    ...Object.keys(base),
    ...Object.keys(mine),
  ]);
  return Object.fromEntries(
    [...keys]
      .filter((key) => key in mine || !(key in base))
      .map((key) => {
        if (!(key in mine)) return [key, row[key]];
        if (remade && key === "config") return [key, mine[key]];
        return [key, overlayChanges(row[key], base[key], mine[key])];
      }),
  );
}

/** Every kind a form body names, outside its lists. */
function kinds(body: unknown): unknown[] {
  if (!isRecord(body)) return [];
  return Object.entries(body).flatMap(([key, value]) =>
    KIND_KEYS.includes(key) ? [value] : kinds(value),
  );
}

// `row` without the member a dotted path names.
function without(row: unknown, path: string): unknown {
  if (!isRecord(row)) return row;
  const [head = "", ...rest] = path.split(".");
  const { [head]: member, ...others } = row;
  if (rest.length === 0 || member === undefined) return others;
  return { ...others, [head]: without(member, rest.join(".")) };
}

function refusal(detail: string): ApiError {
  return new ApiError({ status: 409, title: "Not saved", detail });
}

/**
 * One row, open for editing. Fetched when the form opens and not again under the
 * person's hands. `save` reads it once more and refuses (keeping what was typed)
 * if it is gone or changed since; the next save applies the edits to the new row.
 *
 * `bodyOfRow` is the body the form sends when it is opened on a row and saved
 * untouched: what differs from it is what the person changed. `platformWritten`
 * names members the server changes on its own (a sync's progress, say), which do
 * not count as somebody's change.
 */
export function useEditRow<Row>(
  collection: string,
  id: string | null,
  bodyOfRow: (row: Row) => object,
  platformWritten: string[] = [],
) {
  const queryClient = useQueryClient();
  const path = id === null ? null : `${collection}/${encodeURIComponent(id)}`;
  const query = useQuery({
    queryKey: ["platform", collection, id],
    queryFn: ({ signal }) => apiGet<Row>(path as string, { signal }),
    enabled: path !== null,
    // Every opening reads the row afresh, and nothing refetches it while open.
    gcTime: 0,
    staleTime: Number.POSITIVE_INFINITY,
    // Not even the refreshes an event or a returning tab causes (event-stream).
    meta: { heldByForm: true },
  });
  // The changed row the person has already been told about, for this opening.
  const told = useRef<{ opened: Row; row: Row } | null>(null);
  // A PUT never writes `access`, so a change to it cannot be overwritten.
  const theirs = (row: unknown) =>
    ["access", ...platformWritten].reduce(without, row);

  const save = async (mine: object): Promise<void> => {
    const opened = query.data;
    if (path === null || opened === undefined) {
      throw refusal("This could not be loaded, so it was not saved.");
    }
    let current: Row;
    try {
      current = await apiGet<Row>(path);
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) {
        throw refusal("This no longer exists. Your edits are still here.");
      }
      throw err;
    }
    // Edits made to one kind of thing cannot be laid over another.
    if (!same(kinds(bodyOfRow(current)), kinds(bodyOfRow(opened)))) {
      throw refusal(
        "This became another kind of entry since you opened it, so your edits were not saved. They stay here until you reopen it.",
      );
    }
    const seen = told.current?.opened === opened ? told.current.row : opened;
    if (!same(theirs(current), theirs(seen))) {
      told.current = { opened, row: current };
      throw refusal(
        "This changed since you opened it. Your edits are still here: save again to apply them to the new version.",
      );
    }
    await apiPut(path, overlayChanges(current, bodyOfRow(opened), mine));
    told.current = null;
    // The list and this row.
    await queryClient.invalidateQueries({
      queryKey: ["platform", collection],
    });
  };

  return {
    row: query.data,
    isLoading: query.isLoading,
    error: query.error,
    save,
  };
}
