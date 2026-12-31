// One chat for a session and everything below it. Every message says which
// session it is from. What the person types always goes to the session at the
// top; an approval or a question is answered where it is asked.
import { useEffect, useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { queryKeys } from "@/api/query-client";
import { Banner, Button, EmptyState, Skeleton } from "@/components/ui";
import { PublicCards } from "@/features/artifacts/PublicCard";
import { useDialogStore } from "@/lib/ui-stores";
import { useCanWrite } from "../use-can-write";
import { AgentModelPicker } from "../session/AgentModelPicker";
import { Composer } from "../session/Composer";
import { ContextLine } from "../session/ContextLine";
import { AnswerBoxContext } from "../session/answer-parts/contexts";
import type { SessionRow } from "../session/SessionHeader";
import {
  rowRunning,
  SessionContext,
  useOptimisticMessages,
} from "../session/session-store";
import { TraceDrawer } from "../session/TraceDrawer";
import { gateKeys, OptimisticRow } from "../session/TranscriptList";
import { VirtualRows } from "../session/VirtualRows";
import { tabIdFor, useTabsStore } from "../tabs/tabs-store";
import { LaneFrame } from "./LaneFrame";
import { LaneGateRow, LaneRow, LiveLane } from "./LaneRows";
import { TreeBar } from "./TreeBar";
import { useTreeSessions } from "./use-tree-sessions";

export function MultiplexView({ wid, sid }: { wid: string; sid: string }) {
  const ids = useMemo(() => ({ wid, sid }), [wid, sid]);
  const read = useTreeSessions(wid, sid);
  const name = read.session?.name;

  useEffect(() => {
    const tabId = tabIdFor("multiplex", wid, sid);
    if (name && tabId != null) {
      useTabsStore.getState().setTabTitle(tabId, `Multiplexed: ${name}`);
    }
  }, [name, wid, sid]);

  if (read.gone) {
    return (
      <EmptyState
        heading="This session no longer exists"
        guidance="It may have been deleted, or the link is out of date."
      />
    );
  }
  if (read.session === undefined) {
    return read.failed ? (
      <Banner tone="danger" title="Could not load this chat" />
    ) : (
      <div className="flex flex-1 flex-col gap-3 p-6">
        <Skeleton className="h-10 w-full" />
        <Skeleton className="h-24 w-full" />
        <Skeleton className="h-24 w-2/3" />
      </div>
    );
  }
  return (
    <SessionContext.Provider value={ids}>
      <TreeChat wid={wid} sid={sid} session={read.session} read={read} />
    </SessionContext.Provider>
  );
}

function TreeChat({
  wid,
  sid,
  session,
  read,
}: {
  wid: string;
  sid: string;
  session: SessionRow;
  read: ReturnType<typeof useTreeSessions>;
}) {
  const { lanes, merged, gates } = read;
  const queryClient = useQueryClient();
  const canWrite = useCanWrite(wid);
  const sending = useOptimisticMessages();
  const [picked, setPicked] = useState<string | null>(null);
  const [traceOpen, setTraceOpen] = useState(false);
  const toggleTrace = (): void => setTraceOpen((was) => !was);

  const top = lanes[0];
  const dims = (id: string): boolean => picked !== null && picked !== id;
  const running = rowRunning(session);
  const gateKey = gateKeys();

  // Drawn in this order; the keys and the rows are two views of one list.
  const rows = [
    ...(merged.limiting === null
      ? []
      : [
          {
            key: "load-earlier",
            node: () => (
              <div className="flex justify-center py-2">
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => void read.loadEarlier()}
                >
                  Load earlier messages
                </Button>
              </div>
            ),
          },
        ]),
    ...merged.rows.map((row) => ({
      key: row.key,
      node: () => <LaneRow row={row} dimmed={dims(row.lane.sid)} />,
    })),
    ...gates.map(({ lane, gate }) => ({
      key: gateKey(gate, `${lane.sid}:`),
      node: () => (
        <LaneGateRow lane={lane} gate={gate} dimmed={dims(lane.sid)} />
      ),
    })),
    ...(top === undefined
      ? []
      : sending.map((message) => ({
          key: `sending:${message.clientId}`,
          node: () => (
            <LaneFrame lane={top} dimmed={dims(top.sid)} to>
              <OptimisticRow message={message} />
            </LaneFrame>
          ),
        }))),
    {
      key: "live",
      node: () =>
        lanes.map((lane) => (
          <LiveLane key={lane.sid} lane={lane} dimmed={dims(lane.sid)} />
        )),
    },
  ];

  return (
    <div
      className="flex h-full min-h-0 flex-1 flex-col overflow-hidden"
      data-testid="multiplexed-chat"
    >
      <TreeBar
        lanes={lanes}
        tree={read.tree}
        treeFailed={read.treeFailed}
        leftOut={read.leftOut}
        picked={picked}
        onPick={setPicked}
      />
      <output className="block max-h-24 shrink-0 overflow-y-auto px-4 text-[12px] text-text-muted">
        {read.unread.map(({ lane, first, retry }) => (
          <span key={lane.sid} className="flex items-center gap-2">
            <span className="min-w-0 truncate">
              Could not load {first ? "the messages" : "earlier messages"} of{" "}
              {lane.name}.
            </span>
            <Button
              variant="ghost"
              size="sm"
              aria-label={`Retry ${lane.name}`}
              onClick={retry}
            >
              Retry
            </Button>
          </span>
        ))}
      </output>
      <AnswerBoxContext.Provider value={canWrite ? sid : ""}>
        <VirtualRows
          keys={rows.map((row) => row.key)}
          renderRow={(index) => rows[index]?.node()}
          testId="multiplex-scroll"
        />
      </AnswerBoxContext.Provider>
      {/* The top session's only: a child's is asked in the child's own chat. */}
      <PublicCards sid={sid} />
      <Composer
        wid={wid}
        sid={sid}
        readOnly={!canWrite}
        running={running}
        to={top?.name}
        onNewSession={() =>
          useDialogStore.getState().setSessionDialogOpen(true)
        }
        onToggleTrace={toggleTrace}
        onCompacted={() =>
          void queryClient.invalidateQueries({
            queryKey: queryKeys.session(sid),
          })
        }
        contextLine={<ContextLine session={session} />}
        agentPicker={<AgentModelPicker session={session} wid={wid} sid={sid} />}
      />
      <TraceDrawer
        open={traceOpen}
        onClose={() => setTraceOpen(false)}
        sid={sid}
        initialTurnNo={null}
        sessionRunning={running}
      />
    </div>
  );
}
