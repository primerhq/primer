import { useState, type FormEvent } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, RotateCw, X } from "lucide-react";
import {
  Button,
  Dialog,
  EmptyState,
  Input,
  Textarea,
  TooltipProvider,
} from "@/components/ui";
import { apiGet, apiPost, readRefusal } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import { ConfirmDialog } from "@/features/platform/shared/ConfirmDialog";
import { readGates } from "../session/gates";
import type { AskGateInfo, GateInfo } from "../session/GateCard";
import type { SessionRow } from "../session/SessionHeader";
import { rowRunning } from "../session/session-store";
import { BrowserPage } from "./BrowserPage";
import { DONE, handBack } from "./hand-back";
import { type BrowserInput, useLiveBrowser } from "./use-live-browser";
import { useBrowserParam } from "./use-browser";

// The pop-up that shows one session's browser. Mounted once, open while the
// address carries browser=<sid>. Escape closes it, except while the person
// drives the page and it has the focus: there Escape belongs to the page.
export function BrowserDialog() {
  const { sid } = useBrowserParam();
  if (sid == null) return null;
  return (
    <TooltipProvider>
      <BrowserDialogInner key={sid} sid={sid} />
    </TooltipProvider>
  );
}

const askOf = (gates: GateInfo[]): AskGateInfo | null =>
  gates.find((gate): gate is AskGateInfo => gate.kind === "ask") ?? null;

function BrowserDialogInner({ sid }: { sid: string }) {
  const queryClient = useQueryClient();
  const { close } = useBrowserParam();
  const live = useLiveBrowser(sid);
  const [words, setWords] = useState("");
  const [address, setAddress] = useState("");
  const [addressFocused, setAddressFocused] = useState(false);
  const [mobileText, setMobileText] = useState("");
  const [taking, setTaking] = useState(false);
  const [giving, setGiving] = useState(false);
  const [confirmClear, setConfirmClear] = useState(false);
  // A refused Take control or Hand back.
  const [refused, setRefused] = useState<string | null>(null);
  const problemText = live.lost ?? refused ?? live.problem;

  const sessionQuery = useQuery({
    queryKey: queryKeys.session(sid),
    queryFn: ({ signal }) =>
      apiGet<SessionRow>(`/sessions/${encodeURIComponent(sid)}`, { signal }),
    enabled: sid !== "",
    // The state line and Take control follow the row.
    refetchInterval: 5_000,
  });
  const session = sessionQuery.data ?? null;

  // The open gates, read every 5 s while the pop-up is open, as SessionView
  // does but faster: a question can open the moment the Stop lands.
  const wid = session?.workspace_id ?? "";
  const gatesQuery = useQuery({
    queryKey: queryKeys.sessionGates(wid, sid),
    queryFn: ({ signal }) => readGates(wid, sid, signal),
    enabled: wid !== "" && sid !== "",
    refetchInterval: 5_000,
  });
  const question = askOf(gatesQuery.data ?? []);

  const state = live.state;
  const running = state?.running === true;
  const mayControl = state?.may_control === true;
  const active =
    state?.control === "person" && mayControl && running && live.lost == null;
  const tabs = live.tabs;
  const paused =
    session?.pause_requested === true || session?.status === "paused";
  // At rest with no turn the socket still says "agent": a message would start one.
  const idle = session?.status === "waiting" && !rowRunning(session);
  // Over an approval it pauses first, so once is enough.
  const canTake =
    mayControl &&
    running &&
    (state?.control === "agent" ||
      (state?.control === "approval" && session != null && !paused));

  // What the person does next takes the words about the last try away.
  const forget = (): void => {
    setRefused(null);
    live.clearProblem();
  };
  const act = (message: BrowserInput): void => {
    if (!active) return;
    forget();
    live.send(message);
  };

  const activeTab = tabs.find((tab) => tab.active) ?? tabs[0] ?? null;
  const shownAddress = activeTab?.url ?? "";
  const field = addressFocused ? address : shownAddress;

  const submitAddress = (event: FormEvent): void => {
    event.preventDefault();
    const url = field.trim();
    if (url === "") return;
    act({
      type: "go",
      url: url.includes("://") ? url : `https://${url}`,
    });
  };

  const takeControl = async (): Promise<void> => {
    if (taking) return;
    setTaking(true);
    forget();
    try {
      await apiPost(
        `/sessions/${encodeURIComponent(sid)}/browser/take_control`,
        {},
      );
      void queryClient.invalidateQueries({ queryKey: queryKeys.session(sid) });
    } catch (err) {
      setRefused(readRefusal(err, "That did not work").message);
    } finally {
      setTaking(false);
    }
  };

  const handBackNow = async (): Promise<void> => {
    if (giving) return;
    setGiving(true);
    forget();
    try {
      // Read both again: an open pause or question decides what is sent.
      const { data: now } = await sessionQuery.refetch({ throwOnError: true });
      if (now == null) return;
      const workspace = now.workspace_id ?? "";
      const gates = await queryClient.fetchQuery({
        queryKey: queryKeys.sessionGates(workspace, sid),
        queryFn: ({ signal }) => readGates(workspace, sid, signal),
        staleTime: 0,
      });
      await handBack(now, askOf(gates), words);
      void queryClient.invalidateQueries({ queryKey: queryKeys.session(sid) });
      void queryClient.invalidateQueries({
        queryKey: queryKeys.sessionGates(workspace, sid),
      });
      close();
    } catch (err) {
      setRefused(readRefusal(err, "That did not work").message);
    } finally {
      setGiving(false);
    }
  };

  // The server takes this one with no browser open too.
  const clearSignIns = (): void => {
    setConfirmClear(false);
    forget();
    live.send({ type: "clear_sign_ins" });
  };
  const sendMobileText = (): void => {
    if (mobileText === "") return;
    act({ type: "text", text: mobileText });
    setMobileText("");
  };
  const sendEnter = (): void => {
    for (const kind of ["down", "up"] as const) {
      act({
        type: "key",
        kind,
        key: "Enter",
        code: "Enter",
        text: kind === "down" ? "\r" : "",
        modifiers: 0,
        key_code: 13,
      });
    }
  };

  const lines: string[] = [];
  if (state != null) {
    if (state.control === "agent") {
      lines.push(
        idle ? "The agent is not working now." : "The agent is working.",
      );
    } else if (state.control === "person") {
      if (question != null) {
        lines.push(`The agent asks: ${question.prompt.slice(0, 120)}`);
      } else if (mayControl && running) {
        lines.push("You have the browser. The agent is paused.");
      } else {
        lines.push("The agent is paused.");
      }
    } else if (state.control === "approval") {
      lines.push("The agent waits for your approval. Decide that first.");
    } else {
      lines.push("The agent has finished.");
    }
    if (!mayControl) {
      lines.push("You can watch. Only an admin can take control here.");
    }
  }

  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) close();
      }}
      title="Browser"
      className="w-[min(96vw,1100px)] max-sm:inset-0 max-sm:h-dvh max-sm:max-h-none max-sm:w-screen max-sm:translate-x-0 max-sm:translate-y-0 max-sm:rounded-none"
      onEscapeKeyDown={(event) => {
        if (!active) return;
        const page = document.activeElement?.closest(
          "[data-testid=browser-page]",
        );
        if (page != null) event.preventDefault();
      }}
    >
      <div className="flex min-w-0 flex-col gap-3">
        {tabs.length > 1 ? (
          <div className="flex items-center gap-1 overflow-x-auto">
            {tabs.map((tab) => {
              const label = tab.title === "" ? tab.url : tab.title;
              return (
                <span key={tab.id} className="flex shrink-0 items-center">
                  <button
                    type="button"
                    aria-pressed={tab.active}
                    aria-disabled={active ? undefined : true}
                    className="max-w-[180px] truncate rounded-t-md border-b-2 border-transparent px-2 py-1 text-[12px] text-text-secondary aria-pressed:border-accent aria-pressed:bg-bg-elev aria-pressed:text-text"
                    onClick={() => act({ type: "tab", id: tab.id })}
                  >
                    {label}
                  </button>
                  <button
                    type="button"
                    aria-label={`Close tab ${label}`}
                    aria-disabled={active ? undefined : true}
                    className="rounded p-1 text-text-muted hover:text-text"
                    onClick={() => act({ type: "close_tab", id: tab.id })}
                  >
                    <X aria-hidden="true" size={12} />
                  </button>
                </span>
              );
            })}
          </div>
        ) : null}

        <div className="flex items-center gap-2">
          <Button
            variant="ghost"
            size="icon"
            aria-label="Back"
            blocked={!active}
            onClick={() => act({ type: "back" })}
          >
            <ArrowLeft aria-hidden="true" size={16} />
          </Button>
          <Button
            variant="ghost"
            size="icon"
            aria-label="Reload"
            blocked={!active}
            onClick={() => act({ type: "reload" })}
          >
            <RotateCw aria-hidden="true" size={16} />
          </Button>
          <form className="min-w-0 flex-1" onSubmit={submitAddress}>
            <Input
              aria-label="Address"
              readOnly={!active}
              value={field}
              onFocus={() => {
                setAddressFocused(true);
                setAddress(shownAddress);
              }}
              onBlur={() => setAddressFocused(false)}
              onChange={(e) => setAddress(e.target.value)}
            />
          </form>
        </div>

        {problemText != null ? (
          <div
            className="flex items-center gap-2 text-[13px] text-danger"
            role="alert"
          >
            <span className="min-w-0 flex-1">{problemText}</span>
            {live.lost != null ? (
              <Button variant="secondary" size="sm" onClick={live.reconnect}>
                Reconnect
              </Button>
            ) : null}
          </div>
        ) : null}

        {running || state == null ? (
          <BrowserPage live={live} active={active} />
        ) : (
          <EmptyState
            heading="No browser is open"
            guidance="This page comes back when the agent opens one."
          />
        )}

        {active ? (
          <div className="flex gap-2 sm:hidden">
            <Input
              aria-label="Type or paste into the page"
              placeholder="Type into the page"
              value={mobileText}
              onChange={(e) => setMobileText(e.target.value)}
            />
            <Button variant="secondary" size="sm" onClick={sendMobileText}>
              Send
            </Button>
            <Button variant="secondary" size="sm" onClick={sendEnter}>
              Enter
            </Button>
          </div>
        ) : null}

        {lines.length > 0 ? (
          <div
            data-testid="browser-state"
            className="text-[13px] text-text-secondary"
          >
            {lines.map((line) => (
              <p key={line}>{line}</p>
            ))}
          </div>
        ) : null}

        {canTake ? (
          <Button
            className="self-start"
            variant="primary"
            busy={taking}
            onClick={() => void takeControl()}
          >
            Take control
          </Button>
        ) : null}
        {mayControl && state.control === "person" ? (
          <>
            {question?.choices?.length ? null : (
              <Textarea
                aria-label="What to tell the agent"
                placeholder={DONE}
                value={words}
                onChange={(e) => setWords(e.target.value)}
              />
            )}
            <div className="flex items-center gap-2">
              <Button
                variant="primary"
                busy={giving}
                onClick={() => void handBackNow()}
              >
                Hand back
              </Button>
              {live.lost == null ? (
                <Button variant="ghost" onClick={() => setConfirmClear(true)}>
                  Clear sign-ins
                </Button>
              ) : null}
            </div>
          </>
        ) : null}
        {mayControl && state.control !== "ended" ? (
          <p className="text-[11px] text-text-muted">
            Sign-ins stay in this workspace. Its agents and everyone with full
            access can use them.
          </p>
        ) : null}
      </div>

      {confirmClear ? (
        <ConfirmDialog
          open={confirmClear}
          onOpenChange={setConfirmClear}
          title="Clear sign-ins"
          description="This closes the browser and forgets every sign-in of this workspace."
          confirmLabel="Clear sign-ins"
          onConfirm={clearSignIns}
        />
      ) : null}
    </Dialog>
  );
}
