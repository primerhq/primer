import { ApiError, apiFetch, apiUpload, readRefusal } from "@/api/client";

// Minimal Response stand-in: apiFetch only reads status/ok/statusText/json.
function fakeResponse(status: number, body: unknown): Response {
  return {
    status,
    ok: status >= 200 && status < 300,
    statusText: status === 204 ? "No Content" : `HTTP ${status}`,
    json: async () => body,
  } as unknown as Response;
}

describe("ApiError", () => {
  test("parses the RFC7807 envelope: requestId, code, fieldErrors", () => {
    const err = new ApiError({
      type: "/errors/validation-error",
      title: "Validation Error",
      status: 422,
      detail: null,
      extensions: {
        request_id: "req-abc123",
        errors: [
          { loc: ["body", "name"], msg: "Field required", type: "missing" },
          {
            loc: ["body", "limit"],
            msg: "Input should be less than or equal to 200",
            type: "less_than_equal",
          },
        ],
      },
    });
    expect(err.requestId).toBe("req-abc123");
    expect(err.status).toBe(422);
    expect(err.fieldErrors).toEqual({
      name: "Field required",
      limit: "Input should be less than or equal to 200",
    });
    // Field-shaped validation gets the friendly treatment, not "Validation Error".
    expect(err.title).toBe("Data is incomplete");
    expect(err.detail).toContain("Missing or invalid:");
  });

  test("domain refusals keep the server's own detail", () => {
    const err = new ApiError({
      type: "/errors/in-use",
      title: "Conflict",
      status: 409,
      detail: "in_use_by: 1 agent(s) reference 'p-1' (first: 'builder')",
      extensions: { request_id: "req-1", code: "in_use_by" },
    });
    expect(err.title).toBe("Conflict");
    expect(err.detail).toContain("in_use_by:");
    expect(err.code).toBe("in_use_by");
    expect(err.fieldErrors).toEqual({});
  });
});

describe("readRefusal", () => {
  test("humanizes an in_use_by sentence", () => {
    const err = new ApiError({
      status: 409,
      title: "Conflict",
      detail: "in_use_by: 1 agent(s) reference 'p-1' (first: 'builder')",
      extensions: { code: "in_use_by" },
    });
    const r = readRefusal(err);
    expect(r.code).toBe("in_use_by");
    expect(r.message).toBe(
      "'p-1' is still in use by an agent, for example builder. Remove or change that first.",
    );
  });

  test("bare auth_required code gets its sentence", () => {
    const err = new ApiError({
      status: 401,
      title: "Unauthorized",
      detail: "auth_required",
      extensions: { code: "auth_required" },
    });
    const r = readRefusal(err);
    expect(r.message).toBe("Your session has ended; sign in again.");
    expect(r.requestId).toBeNull();
  });

  test("forbidden_role gets its sentence", () => {
    const err = new ApiError({
      status: 403,
      title: "Forbidden",
      detail: "forbidden_role",
      extensions: { code: "forbidden_role" },
    });
    expect(readRefusal(err).message).toBe("Your role does not allow this.");
  });

  test("duplicate channel refusal is spoken plainly", () => {
    const err = new ApiError({
      status: 409,
      title: "Conflict",
      detail:
        "Channel with provider_id='rev-slack', external_id='C0AAAA0001' already exists (id='channel-1')",
    });
    const r = readRefusal(err);
    expect(r.message).toContain("already exists: channel-1.");
  });

  test("network errors (status 0) carry the fetch message as their sentence", () => {
    const err = new ApiError({
      type: "/errors/network-error",
      title: "Network error",
      detail: "Failed to fetch",
      status: 0,
    });
    const r = readRefusal(err, "Could not reach the server");
    expect(r.code).toBeNull();
    expect(r.sentence).toBe("Failed to fetch");
    expect(r.message).toBe("Failed to fetch");
  });

  test("single validation error is named under its field", () => {
    const err = new ApiError({
      status: 422,
      title: "Validation Error",
      extensions: {
        errors: [
          {
            loc: ["body", "name"],
            msg: "String should have at least 1 character",
          },
        ],
      },
    });
    const r = readRefusal(err);
    expect(r.field).toBe("name");
    expect(r.message.startsWith("name: ")).toBe(true);
  });
});

describe("apiFetch", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  test("normalizes bare paths to /v1/ and sends same-origin credentials", async () => {
    const fetchMock = vi.fn(async (_url: string, init: RequestInit) => {
      expect(init.credentials).toBe("same-origin");
      return fakeResponse(200, { ok: true });
    });
    vi.stubGlobal("fetch", fetchMock);
    await apiFetch("GET", "workspaces");
    expect(fetchMock).toHaveBeenCalled();
    const firstCall = fetchMock.mock.calls[0];
    expect(firstCall).toBeDefined();
    const [url] = firstCall ?? [];
    expect(url).toBe("/v1/workspaces");
  });

  test("204 resolves as undefined", async () => {
    vi.stubGlobal("fetch", async () => fakeResponse(204, null));
    const result = await apiFetch<undefined>("DELETE", "/v1/workspaces/w1");
    expect(result).toBeUndefined();
  });

  test("preserves the single T0103a retry on 502 provider-error", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        fakeResponse(502, {
          type: "/errors/provider-error",
          title: "Provider error",
          status: 502,
          detail:
            'ERROR: duplicate key value violates unique constraint "pg_type_typname_nsp_index"',
        }),
      )
      .mockResolvedValueOnce(fakeResponse(200, { retried: true }));
    vi.stubGlobal("fetch", fetchMock);
    const result = await apiFetch<{ retried: boolean }>("POST", "/v1/agents");
    expect(result).toEqual({ retried: true });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  test("a non-matching 502 is NOT retried", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      fakeResponse(502, {
        type: "/errors/provider-error",
        title: "Provider error",
        status: 502,
        detail: "upstream exploded",
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    await expect(apiFetch("GET", "/v1/agents")).rejects.toThrow(ApiError);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe("apiUpload", () => {
  class FakeRequest {
    static last: FakeRequest;
    upload: { onprogress?: (e: unknown) => void } = {};
    onload?: () => void;
    onerror?: () => void;
    onabort?: () => void;
    status = 0;
    statusText = "";
    responseText = "";
    open = vi.fn();
    setRequestHeader = vi.fn();
    send = vi.fn();
    abort = vi.fn(() => this.onabort?.());
    constructor() {
      FakeRequest.last = this;
    }
    answer(status: number, body: unknown) {
      this.status = status;
      this.responseText = JSON.stringify(body);
      this.onload?.();
    }
  }
  const file = new Blob(["hello"]);

  beforeEach(() => {
    vi.stubGlobal("XMLHttpRequest", FakeRequest);
  });

  test("sends the file, says how far it is, and answers with the JSON", async () => {
    const onProgress = vi.fn();
    const done = apiUpload("/files?path=a", file, { onProgress });
    const { last } = FakeRequest;
    expect(last.open).toHaveBeenCalledWith("PUT", "/v1/files?path=a");
    expect(last.send).toHaveBeenCalledWith(file);

    last.upload.onprogress?.({ lengthComputable: true, loaded: 1, total: 4 });
    last.upload.onprogress?.({ lengthComputable: false, loaded: 2, total: 0 });
    expect(onProgress.mock.calls).toEqual([[0.25]]);

    last.answer(200, { path: "a" });
    await expect(done).resolves.toEqual({ path: "a" });
  });

  test("a refusal is an ApiError with the server's words", async () => {
    const done = apiUpload("/files?path=a", file);
    FakeRequest.last.answer(409, {
      status: 409,
      title: "Conflict",
      detail: "That path is taken.",
    });
    await expect(done).rejects.toMatchObject({
      status: 409,
      detail: "That path is taken.",
    });
  });

  test.each([401, 413])(
    "a %i asks whether the person is still signed in",
    async (status) => {
      const fetched = vi.fn(async () =>
        fakeResponse(200, { authenticated: true }),
      );
      vi.stubGlobal("fetch", fetched);
      const done = apiUpload("/files?path=a", file);
      FakeRequest.last.answer(status, { status, title: "No" });
      await expect(done).rejects.toMatchObject({ status });
      expect(fetched).toHaveBeenCalledWith(
        "/v1/auth/status",
        expect.anything(),
      );
      await new Promise((tick) => setTimeout(tick, 0)); // the probe is over
    },
  );

  test("a broken connection is an ApiError, a cancelled upload an AbortError", async () => {
    const broken = apiUpload("/files?path=a", file);
    FakeRequest.last.onerror?.();
    await expect(broken).rejects.toBeInstanceOf(ApiError);

    const stop = new AbortController();
    const cancelled = apiUpload("/files?path=a", file, { signal: stop.signal });
    stop.abort();
    expect(FakeRequest.last.abort).toHaveBeenCalled();
    await expect(cancelled).rejects.toMatchObject({ name: "AbortError" });
  });
});

describe("401 burst auth-status latch", () => {
  test("one probe, latched sessionExpired, primer:session-expired event", async () => {
    vi.resetModules();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (url === "/v1/auth/status") {
          return fakeResponse(200, { authenticated: false });
        }
        return fakeResponse(401, {
          type: "/errors/auth",
          title: "Unauthorized",
          status: 401,
          detail: "auth_required",
        });
      }),
    );
    const client = await import("@/api/client");

    const seen: CustomEvent[] = [];
    const listener = (e: Event) => seen.push(e as CustomEvent);
    window.addEventListener("primer:session-expired", listener);

    await expect(
      client.apiFetch("GET", "/v1/workspaces"),
    ).rejects.toBeInstanceOf(client.ApiError);
    // Let the fire-and-forget probe settle.
    await new Promise((r) => setTimeout(r, 0));
    await new Promise((r) => setTimeout(r, 0));

    expect(client.sessionExpired).toBe(true);
    expect(seen.length).toBe(1);
    expect(seen[0]?.type).toBe("primer:session-expired");

    // A second 401 must not re-probe: the latch is already set.
    const fetchMock = vi.fn(async (_url: string) =>
      fakeResponse(401, { status: 401, title: "Unauthorized" }),
    );
    vi.stubGlobal("fetch", fetchMock);
    await expect(client.apiFetch("GET", "/v1/agents")).rejects.toBeInstanceOf(
      client.ApiError,
    );
    await new Promise((r) => setTimeout(r, 0));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0]?.[0]).toBe("/v1/agents");

    window.removeEventListener("primer:session-expired", listener);
  });
});
