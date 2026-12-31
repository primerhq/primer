import type { Approval } from "@/artifact/ApprovalPopup";
import { PageError, type PortCall } from "@/artifact/frame-port";

/** One thing a page asks for: the server's `Need`. */
export type Need =
  | { kind: "agent" | "graph" | "tool"; id: string }
  | { kind: "collection"; id: string; change: boolean }
  | { kind: "api"; method: string; path: string }
  | { kind: "everything" };

export type Question =
  | { kind: "permission"; missing: Need[] }
  | { kind: "sign-in" }
  | { kind: "approval"; approval: Approval };

/** What the viewer is asked. The answer is whether they said yes. Once `gone`, it is asked no more, and the answer is no. */
export type Ask = (question: Question, gone?: AbortSignal) => Promise<boolean>;

interface Page {
  id: string;
  version: number | null;
}

interface PageRequest {
  path: string;
  method: string;
  headers: [string, string][];
  body?: ArrayBuffer;
}

/** A new pass is fetched when the one at hand has less than this left. */
const SPARE_MS = 60_000;

/** How long a browser takes the click on "Not now" for one that the page may use, and a second more. */
const CLICK_MS = 6_000;

const notAllowed = () =>
  new PageError(
    "not-allowed",
    "The viewer did not allow this page to use primer.",
  );

/** A request with the viewer's own session, which the page never gets to make. */
export async function send(address: string | URL, init: RequestInit) {
  try {
    return await fetch(address, { cache: "no-store", ...init });
  } catch (error) {
    if (init.signal?.aborted) throw error;
    throw new PageError("unreachable", "primer cannot be reached.");
  }
}

export const asJson = (method: string, body: unknown): RequestInit => ({
  method,
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body),
});

/** What a refusal says, or nothing for any other answer. */
async function refusalIn(response: Response) {
  if (response.status !== 401 && response.status !== 403) return null;
  const answer = await response
    .clone()
    .json()
    .catch(() => null);
  const code: unknown = answer?.extensions?.code;
  return {
    code,
    detail: String(answer?.detail ?? ""),
    missing: (answer?.extensions?.missing ?? []) as Need[],
  };
}

/** What an answer holds, or why there is none. */
export async function answerIn<T>(response: Response): Promise<T> {
  if (response.status >= 500)
    throw new PageError("unreachable", "primer has a problem right now.");
  const text = await response.text();
  if (response.ok) return (text ? JSON.parse(text) : null) as T;
  let why: unknown;
  try {
    const { detail, extensions } = JSON.parse(text);
    why = extensions?.errors?.[0]?.msg ?? detail;
  } catch {
    // not from primer
  }
  throw new PageError(
    response.status === 404 ? "gone" : "failed",
    typeof why === "string" ? why : "primer did not take this.",
  );
}

/** Whether the server could read the path as one that is for the shell. One that cannot be read may be anything. */
function isForTheShell(url: URL): boolean {
  try {
    return decodeURIComponent(url.pathname).startsWith("/v1/page/");
  } catch {
    return true;
  }
}

/** The calls of one page to primer, made as its viewer. The pass stays in here: the page asks, and gets the answer. */
export class PageCalls {
  private pass: { token: string; until: number } | null = null;
  private getting: Promise<string> | null = null;
  /** Why the page gets nothing until it asks again on a click, and since when. */
  private refused: PageError | null = null;
  private refusedAt = 0;
  /** The viewer took everything back and primer does not know it yet. */
  private standing = false;

  constructor(
    private readonly page: Page,
    private readonly ask: Ask,
    private readonly onLive: (version: number | null) => void,
  ) {}

  /** `fetch` for the page: the status and the headers first, then the body as it comes. */
  readonly fetch = async (data: unknown, call: PortCall): Promise<void> => {
    const { path, method, headers, body } = data as PageRequest;
    const url = new URL(String(path), window.location.origin);
    // What is under /v1/page/ answers the shell, which knows what of it is for the page.
    if (
      url.origin !== window.location.origin ||
      !url.pathname.startsWith("/v1/") ||
      isForTheShell(url)
    )
      throw new PageError(
        "not-allowed",
        "A page can call addresses under /v1/ only.",
      );
    const { signal } = call;
    const response = await this.request(url, { method, headers, body, signal });

    call.part({
      status: response.status,
      statusText: response.statusText,
      headers: [...response.headers],
    });
    const reader = response.body?.getReader();
    for (;;) {
      const piece = await reader?.read();
      if (!piece || piece.done) return;
      call.part(piece.value, [piece.value.buffer]);
    }
  };

  /** One request with the pass. Throws when the viewer or the pass is in the way; any other refusal is an answer. */
  async request(address: string | URL, init: RequestInit): Promise<Response> {
    const attempt = async () => {
      const token = await this.currentPass();
      init.signal?.throwIfAborted();
      const headers = new Headers(init.headers);
      headers.set("Authorization", `Bearer ${token}`);
      const response = await send(address, {
        ...init,
        headers,
        credentials: "omit",
        redirect: "error",
      });
      const refusal = await refusalIn(response);
      if (refusal?.code === "pass-not-good" && this.pass?.token === token)
        this.pass = null;
      return { response, refusal };
    };
    let { response, refusal } = await attempt();
    // Nothing ran: the viewer allowed something in another tab, or the pass grew old on the way.
    if (refusal?.code === "pass-not-good")
      ({ response, refusal } = await attempt());
    if (refusal?.code === "pass-not-good")
      throw new PageError("gone", refusal.detail);
    if (refusal?.code === "missing-item" || refusal?.code === "not-allowed")
      throw new PageError(refusal.code, refusal.detail, refusal.missing);
    return response;
  }

  /** The page wants the viewer to be asked, also when they said no before. Only a click gets it that, and not the one that said no. */
  readonly allow = async (): Promise<void> => {
    const clicked =
      navigator.userActivation?.isActive &&
      Date.now() - this.refusedAt > CLICK_MS;
    if (this.refused && (this.standing || !clicked)) throw this.refused;
    this.refused = null;
    await this.currentPass();
  };

  /** What the viewer allows the page now. */
  async allowed(): Promise<Need[]> {
    const response = await send(`/a/_permission/${this.page.id}`, {});
    if (!response.ok) throw new Error("This could not be read.");
    const items: Need[] = await response.json();
    // Taken back after all, by an answer that got lost or in another tab.
    if (items.length === 0) this.standing = false;
    return items;
  }

  /** The viewer takes back what they allowed. */
  async takeBack(): Promise<void> {
    // At once and here, whatever primer answers.
    this.standing = true;
    this.pass = null;
    this.refuse(notAllowed());
    const response = await send(`/a/_permission/${this.page.id}`, {
      method: "DELETE",
    });
    if (!response.ok) throw new Error("This could not be taken back.");
    this.standing = false;
  }

  /** Throws when the page gets nothing any more: what was on its way then must not ask the viewer. */
  check() {
    if (this.refused) throw this.refused;
  }

  private refuse(why: PageError): PageError {
    this.refused = why;
    this.refusedAt = Date.now();
    return why;
  }

  private currentPass(): Promise<string> {
    if (this.refused) return Promise.reject(this.refused);
    if (this.pass && this.pass.until - Date.now() > SPARE_MS)
      return Promise.resolve(this.pass.token);
    this.getting ??= this.newPass().finally(() => {
      this.getting = null;
    });
    return this.getting;
  }

  private async newPass(): Promise<string> {
    const { id, version } = this.page;
    for (;;) {
      const response = await send(
        `/a/_pass/${id}`,
        asJson("POST", { version }),
      );
      if (response.ok) {
        const { token, expires_in, live } = await response.json();
        this.pass = { token, until: Date.now() + expires_in * 1000 };
        this.onLive(live);
        return token;
      }
      const refusal = await refusalIn(response);
      if (response.status === 401) {
        await this.ask({ kind: "sign-in" });
        throw this.refuse(
          new PageError("signed-out", "The viewer is not signed in."),
        );
      }
      if (response.status >= 500)
        throw new PageError("unreachable", "primer has a problem right now.");
      if (refusal?.code !== "permission-needed")
        throw new PageError("gone", "This page was changed or taken back.");
      if (refusal.missing.length === 0)
        throw new PageError(
          "missing-item",
          "This page did not say what it needs from primer.",
        );
      if (!(await this.ask({ kind: "permission", missing: refusal.missing })))
        throw this.refuse(notAllowed());
      // What stood in the question and nothing else. When something else is missing by now, none of it counts and the next round asks.
      const allowed = await send(
        `/a/_permission/${id}`,
        asJson("POST", { version, needs: refusal.missing }),
      );
      if (allowed.status >= 500)
        throw new PageError("unreachable", "primer has a problem right now.");
      if (!allowed.ok && allowed.status !== 401 && allowed.status !== 409)
        throw new PageError("gone", "This page was changed or taken back.");
    }
  }
}
