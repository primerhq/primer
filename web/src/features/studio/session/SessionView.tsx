// The session view: the surface that combines the header, banners, the
// virtualized transcript, wait controls, the composer and the trace drawer.
// It seeds the session store from REST, retains the workspace tap, polls the
// pending approval/question gates, and handles a 404 (a session that no longer
// exists) with a clean empty state.
import { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, Square } from "lucide-react";
import {
  Banner,
  Button,
  EmptyState,
  Skeleton,
  useToastStore,
} from "@/components/ui";
import { ApiError, apiGet, apiPost } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import { useAuth } from "@/features/auth/useAuth";
import { useDialogStore } from "@/lib/ui-stores";
import { useTabsStore, tabIdFor } from "../tabs/tabs-store";
import type {
  Access,
  SessionPendingYieldItem,
  SessionPendingYieldsResp,
} from "@/api/types";
import {
  retainSessionStore,
  releaseSessionStore,
  getSessionStore,
  seedSessionTail,
  loadEarlierRecords,
  setWorkspaceConnState,
  syncSessionRow,
} from "./session-store";
import { SessionContext } from "./session-store";
import { retainWorkspaceTap, hubConnState } from "./tap-hub";
import { SessionHeader, type SessionRow } from "./SessionHeader";
import { TranscriptList } from "./TranscriptList";
import { WaitControls } from "./WaitControls";
import { Composer } from "./Composer";
import { TraceDrawer } from "./TraceDrawer";
import type { GateInfo } from "./GateCard";
import { failureWords } from "./session-store";

// One list entry becomes one card. A tool-approval gate carries the literal
// gated call in its resume metadata; a question carries the prompt and its
// choices. Every other kind (a machine wait: sleep, watch_files, ...) is not
// a request for a person and earns no card here.
function gatesFromPendingItems(items: SessionPendingYieldItem[]): GateInfo[] {
  const gates: GateInfo[] = [];
  for (const item of items) {
    if (item.kind === "approval") {
      const original = item.resume_metadata?.original_call;
      gates.push({
        kind: "approval",
        tool_call_id: item.tool_call_id ?? "",
        gate_id: item.gate_id ?? null,
        event_key: item.event_key ?? null,
        tool_name: original?.name ?? item.prompt ?? "tool call",
        arguments: original?.arguments,
      });
    } else if (item.kind === "ask_user") {
      gates.push({
        kind: "ask",
        tool_call_id: item.tool_call_id ?? "",
        gate_id: item.gate_id ?? null,
        event_key: item.event_key ?? null,
        prompt: item.prompt ?? "",
        choices: item.resume_metadata?.choices ?? null,
        multiple: item.resume_metadata?.multiple ?? false,
        allow_other: item.resume_metadata?.allow_other ?? true,
      });
    }
  }
  return gates;
}

export interface SessionViewProps {
  // Optional overrides: the tab host renders sessions outside a route with
  // :sid params (split groups, deep links). Route params remain the fallback.
  wid?: string;
  sid?: string;
}

export function SessionView({
  wid: widProp,
  sid: sidProp,
}: SessionViewProps = {}) {
  const params = useParams();
  const wid = widProp ?? params.wid ?? "";
  const sid = sidProp ?? params.sid ?? "";
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { isAdmin, auth } = useAuth();

  const [traceOpen, setTraceOpen] = useState(false);
  // The turn the trace drawer is pinned to: null lets the drawer pick the
  // latest active turn on its own. An assistant row's trace icon pins one
  // turn; the header (and composer) toggle always lets the drawer choose.
  const [traceTurnNo, setTraceTurnNo] = useState<number | null>(null);
  const [hasOlder, setHasOlder] = useState(false);

  // The session row. A 404 is the authoritative "this session no longer
  // exists"; anything else that fails shows an error banner.
  const sessionQuery = useQuery({
    queryKey: queryKeys.session(sid),
    queryFn: ({ signal }) =>
      apiGet<SessionRow>(`/sessions/${encodeURIComponent(sid)}`, { signal }),
    enabled: sid !== "",
    retry: (count, error) =>
      !(error instanceof ApiError && error.status === 404) && count < 2,
  });

  const notFound =
    sessionQuery.error instanceof ApiError && sessionQuery.error.status === 404;

  // Write access: the row's owners plus "full" grants write; admins always
  // write. Read-only workspaces disable every write action.
  const accessQuery = useQuery({
    queryKey: queryKeys.workspaceAccess(wid),
    queryFn: ({ signal }) =>
      apiGet<Access>(`/workspaces/${encodeURIComponent(wid)}/access`, {
        signal,
      }),
    enabled: wid !== "" && !isAdmin,
  });
  const userId = auth?.principal?.id ?? null;
  const canWrite =
    isAdmin ||
    Boolean(
      userId != null &&
        (accessQuery.data?.owners?.includes(userId) ||
          accessQuery.data?.grants?.[userId] === "full"),
    );

  const session = sessionQuery.data ?? null;
  const ended = session?.status === "ended";
  const sessionRunning =
    session != null &&
    (session.turn_status === "running" ||
      session.turn_status === "claimable" ||
      session.turn_status === "arming" ||
      session.status === "running");

  // Mirror the row's live-turn fields into the session store so the
  // activity indicator (ActiveStreamingTurn) can read them: the row is the
  // server's authoritative view of the turn's status, phase and start time.
  useEffect(() => {
    if (session == null) return;
    syncSessionRow(getSessionStore(wid, sid), session);
  }, [
    wid,
    sid,
    session,
    session?.status,
    session?.turn_status,
    session?.agent_phase,
    session?.turn_started_at,
    session?.turn_no,
  ]);

  // The tab bar shows the session's real name once the row loads: the tab
  // opened with a generic "Session <ref>" placeholder title.
  const sessionName = session?.name ?? null;
  useEffect(() => {
    if (sessionName == null || sessionName === "") return;
    const tabId = tabIdFor("session", wid, sid);
    if (tabId != null) {
      useTabsStore.getState().setTabTitle(tabId, sessionName);
    }
  }, [sessionName, wid, sid]);

  // ---- the session store: seed, retain, tap ------------------------------
  useEffect(() => {
    if (wid === "" || sid === "") return undefined;
    const handle = getSessionStore(wid, sid);
    retainSessionStore(handle);
    // Seed the connState from any already-open hub so a late store is not
    // stuck at "connecting".
    const hubState = hubConnState(wid);
    if (hubState != null) setWorkspaceConnState(wid, hubState);
    let cancelled = false;
    void seedSessionTail(handle).then((older) => {
      if (!cancelled) setHasOlder(older);
    });
    const releaseTap = retainWorkspaceTap(wid, () => undefined);
    return () => {
      cancelled = true;
      releaseTap();
      releaseSessionStore(handle);
    };
  }, [wid, sid]);

  // ---- pending gates (approval + question) --------------------------------
  // ONE read of the session's own pending list: every undecided gate, one
  // entry each (a graph fan-out can park on several at once, and a provider
  // may repeat one tool_call_id across them). The two single-gate routes are
  // no longer read here; they stay on the server for other callers.
  const gatesQuery = useQuery({
    queryKey: queryKeys.sessionGates(wid, sid),
    queryFn: async ({ signal }) => {
      const resp = await apiGet<SessionPendingYieldsResp>(
        `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/yields/pending`,
        { signal },
      );
      return gatesFromPendingItems(resp.items ?? []);
    },
    enabled: sid !== "" && !ended,
    refetchInterval: 15_000,
  });
  const gates = useMemo(() => gatesQuery.data ?? [], [gatesQuery.data]);

  // A session that waits for nothing a person can answer, while its turn is
  // still running, is waiting on its own tools: show that it is running, and
  // offer Stop (spec section 7.2: it is not "waiting for a person"). A
  // parked session with no open gate falls here; a session that parks on a
  // machine wait (sleep, watch_files) has its own wait bar in WaitControls
  // instead, so the two never stack.
  const jobsRunningBar =
    session != null &&
    !ended &&
    session.parked_status != null &&
    sessionRunning &&
    gates.length === 0 &&
    WaitControls.waitParkOf(session) == null;

  const pushToast = useToastStore((s) => s.push);
  const onStopJobs = useCallback((): void => {
    void apiPost(
      `/workspaces/${encodeURIComponent(wid)}/sessions/${encodeURIComponent(sid)}/interrupt`,
      {},
    )
      .then(() => pushToast({ tone: "success", message: "Turn stopped" }))
      .catch(() =>
        pushToast({ tone: "error", message: "Could not stop the turn" }),
      );
  }, [wid, sid, pushToast]);

  const onGateResolved = (): void => {
    void queryClient.invalidateQueries({
      queryKey: queryKeys.sessionGates(wid, sid),
    });
    void queryClient.invalidateQueries({ queryKey: queryKeys.session(sid) });
  };

  const onLoadEarlier = async (): Promise<void> => {
    const handle = getSessionStore(wid, sid);
    const older = await loadEarlierRecords(handle);
    setHasOlder(older);
  };

  // ---- 404: a session that no longer exists ------------------------------
  if (notFound) {
    return (
      <div className="flex flex-1 items-center justify-center">
        <EmptyState
          heading="This session no longer exists"
          guidance="It may have been deleted, or the link is out of date."
          action={
            <Button
              variant="primary"
              onClick={() => navigate(`/studio/w/${encodeURIComponent(wid)}`)}
            >
              <ArrowLeft aria-hidden="true" size={14} />
              Back to workspace
            </Button>
          }
        />
      </div>
    );
  }

  if (sessionQuery.isPending || session == null) {
    return (
      <div className="flex flex-1 flex-col gap-3 p-6">
        <Skeleton className="h-10 w-full" />
        <Skeleton className="h-24 w-full" />
        <Skeleton className="h-24 w-2/3" />
      </div>
    );
  }

  return (
    <SessionContext.Provider value={{ wid, sid }}>
      <div className="flex h-full min-h-0 flex-1 flex-col overflow-hidden">
        <SessionHeader
          session={session}
          wid={wid}
          sid={sid}
          canWrite={canWrite}
          traceOpen={traceOpen}
          onTraceToggle={() => {
            setTraceTurnNo(null);
            setTraceOpen((v) => !v);
          }}
        />

        {ended ? <EndedBanner session={session} /> : null}

        <TranscriptList
          gates={gates}
          canDecide={canWrite}
          hasOlder={hasOlder}
          onLoadEarlier={() => void onLoadEarlier()}
          onGateResolved={onGateResolved}
          onOpenTrace={(turnNo) => {
            setTraceTurnNo(turnNo ?? null);
            setTraceOpen(true);
          }}
        />

        {jobsRunningBar ? (
          <div
            className="shrink-0 border-t border-border-subtle px-4 py-2"
            data-testid="jobs-running-bar"
          >
            <div className="flex items-center gap-3 py-1">
              <span className="text-[13px] text-text-secondary">
                Tools are running
              </span>
              <span className="flex-1" />
              {canWrite ? (
                <Button
                  variant="secondary"
                  size="sm"
                  onClick={onStopJobs}
                  data-testid="stop-jobs"
                >
                  <Square aria-hidden="true" size={12} />
                  Stop
                </Button>
              ) : (
                <span className="text-[12px] text-text-muted">
                  You need full access to this workspace to stop it.
                </span>
              )}
            </div>
          </div>
        ) : null}

        <WaitControls sid={sid} session={session} canDecide={canWrite} />

        <Composer
          wid={wid}
          sid={sid}
          readOnly={!canWrite}
          running={sessionRunning}
          onNewSession={() =>
            useDialogStore.getState().setSessionDialogOpen(true)
          }
          onToggleTrace={() => {
            setTraceTurnNo(null);
            setTraceOpen((v) => !v);
          }}
        />

        <TraceDrawer
          open={traceOpen}
          onClose={() => setTraceOpen(false)}
          sid={sid}
          initialTurnNo={traceTurnNo}
          sessionRunning={sessionRunning}
        />
      </div>
    </SessionContext.Provider>
  );
}

// The ended banner: plain-language reason + next-step guidance.
function EndedBanner({ session }: { session: SessionRow }) {
  const reason = session.ended_reason ?? null;
  const detail = session.ended_detail ?? null;
  if (reason == null && detail == null) return null;
  const words = detail != null ? failureWords(detail) : null;
  const tone =
    reason === "failed"
      ? "danger"
      : reason === "cancelled"
        ? "info"
        : "success";
  return (
    <Banner
      tone={tone}
      title={
        reason === "failed"
          ? "Session ended: the turn failed"
          : reason === "cancelled"
            ? "Session ended"
            : "Session completed"
      }
    >
      {words != null ? (
        <span>
          {words.what}. {words.next}
        </span>
      ) : (
        <span>{detail ?? reason}</span>
      )}
    </Banner>
  );
}
