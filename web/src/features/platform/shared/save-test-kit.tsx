// What the "a save keeps every setting" tests share. Imported by tests only.
import { render } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import type { ReactElement } from "react";
import type { components } from "@/api/schema";

export type Schemas = components["schemas"];

/**
 * A row with EVERY field present and set, at every depth. A field the server's
 * model gains appears in schema.d.ts and fails `pnpm typecheck` here until the
 * test row names it, so the save tests keep covering the whole model.
 */
export type Full<T> = T extends readonly (infer Item)[]
  ? Full<Item>[]
  : T extends object
    ? { [K in keyof T]-?: Full<Exclude<T[K], null | undefined>> }
    : T;

export function renderPage(
  element: ReactElement,
  section: string,
  path: string,
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path={`/platform/${section}/*`} element={element} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...view, client };
}

export const ACCESS: Full<Schemas["Access"]> = {
  owners: ["user-1"],
  grants: { "user-2": "read" },
  public: true,
  public_tools: ["search__find"],
  members: ["user-1"],
  rev: 3,
};
