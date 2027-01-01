import { act, waitFor } from "@testing-library/react";
import type { QueryClient, QueryKey } from "@tanstack/react-query";
import { expect } from "vitest";

// A read that was asked for is not yet on the screen: wait for its answer and for the draw after it.
export async function drawn(client: QueryClient, key: QueryKey): Promise<void> {
  await waitFor(() => expect(client.getQueryData(key)).toBeDefined());
  await act(() => new Promise((done) => setTimeout(done, 0)));
}
