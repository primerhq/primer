// The Subscriptions tab: everything that can wake the session in front, with
// the same menu by right click and behind the "..." button.
import { useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { Bell, MoreHorizontal } from "lucide-react";
import { ApiError, apiGet, apiPost } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import type { Subscription, WorkspaceSession } from "@/api/types";
import {
  ContextMenu,
  ContextMenuItem,
  DropdownMenu,
  DropdownMenuItem,
  EmptyState,
  Skeleton,
  useToastStore,
} from "@/components/ui";
import { relativeTime } from "@/lib/time";
import { useSubscriptions } from "./subscriptions";

export function SubscriptionsPanel({ sid }: { sid: string | null }) {
  const { items, isPending, failed } = useSubscriptions(sid);

  if (sid == null) {
    return (
      <EmptyState
        icon={Bell}
        heading="No session open"
        guidance="Open a session to see what it is subscribed to."
      />
    );
  }
  if (failed) {
    return (
      <EmptyState
        icon={Bell}
        heading="Could not load the subscriptions"
        guidance="They are read again in a moment."
      />
    );
  }
  if (isPending) {
    return (
      <div className="flex flex-col gap-2 p-3">
        <Skeleton className="h-10 w-full" />
        <Skeleton className="h-10 w-2/3" />
      </div>
    );
  }
  if (items.length === 0) {
    return (
      <EmptyState
        icon={Bell}
        heading="No subscriptions"
        guidance="When an agent waits for an event, a file or a trigger, it is listed here."
      />
    );
  }
  return (
    <ul aria-label="Subscriptions" className="flex flex-col gap-0.5 p-2">
      {items.map((item) => (
        <SubscriptionRow key={item.id} sid={sid} item={item} />
      ))}
    </ul>
  );
}

// A time of today, or with its day when it is older.
function clock(iso: string): string {
  const then = new Date(iso);
  const time = then.toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
  });
  if (then.toDateString() === new Date().toDateString()) return time;
  return `${then.toLocaleDateString([], { month: "short", day: "numeric" })} ${time}`;
}

function metaLine(item: Subscription): string {
  if (item.tool_name === "trigger") return "from a trigger";
  const until = item.ends_at ? `, until ${clock(item.ends_at)}` : "";
  if (!item.repeat) {
    const since = item.created_at ? `, since ${clock(item.created_at)}` : "";
    return `once${since}${until}`;
  }
  const times = item.fired_count === 1 ? "time" : "times";
  const fired =
    item.fired_count === 0
      ? "not fired yet"
      : `fired ${item.fired_count} ${times}, last ${relativeTime(item.last_fired_at)}`;
  return `every time, ${fired}${until}`;
}

function SubscriptionRow({ sid, item }: { sid: string; item: Subscription }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const pushToast = useToastStore((s) => s.push);
  const title = item.description || item.on;
  const watched = item.waits_for_session;

  const cancel = (): void => {
    void apiPost(
      `/sessions/${encodeURIComponent(sid)}/waits/${encodeURIComponent(item.id)}/cancel`,
      { reason: null },
    )
      .then(() => {
        pushToast({ tone: "success", message: "Subscription cancelled" });
      })
      .catch((err: unknown) => {
        pushToast(
          err instanceof ApiError && err.status === 409
            ? { tone: "info", message: "That subscription is already over" }
            : { tone: "error", message: "Could not cancel the subscription" },
        );
      })
      .finally(() => {
        void queryClient.invalidateQueries({
          queryKey: queryKeys.sessionWaits(sid),
        });
      });
  };

  // The watched session can live in another workspace: ask where.
  const openWatched = (target: string): void => {
    void apiGet<WorkspaceSession>(`/sessions/${encodeURIComponent(target)}`)
      .then((row) => {
        navigate(
          `/studio/w/${encodeURIComponent(row.workspace_id)}/s/${encodeURIComponent(target)}`,
        );
      })
      .catch(() => {
        pushToast({ tone: "error", message: "Could not open that session" });
      });
  };

  const copyId = async (): Promise<void> => {
    try {
      await navigator.clipboard.writeText(item.id);
      pushToast({ tone: "success", message: "Id copied" });
    } catch {
      pushToast({ tone: "error", message: "Could not copy the id" });
    }
  };

  const entries = [
    ...(item.can_cancel ? [{ label: "Cancel subscription", run: cancel }] : []),
    ...(watched
      ? [
          {
            label: "Open the session it waits for",
            run: () => openWatched(watched),
          },
        ]
      : []),
    { label: "Copy id", run: () => void copyId() },
  ];

  return (
    <li>
      <ContextMenu
        menu={entries.map((e) => (
          <ContextMenuItem key={e.label} onSelect={e.run}>
            {e.label}
          </ContextMenuItem>
        ))}
      >
        <div
          className="flex items-start gap-1 rounded-md px-2 py-1.5 hover:bg-bg-hover"
          data-testid={`subscription:${item.id}`}
        >
          <div className="min-w-0 flex-1 break-words">
            <p className="text-[13px] text-text">{title}</p>
            {item.description ? (
              <p className="text-[12px] text-text-muted">{item.on}</p>
            ) : null}
            <p className="text-[12px] tabular-nums text-text-muted">
              {metaLine(item)}
            </p>
          </div>
          <DropdownMenu
            trigger={
              <button
                type="button"
                aria-label={`Actions for ${title}`}
                className="shrink-0 rounded-md p-1.5 text-text-muted hover:bg-bg-hover hover:text-text max-sm:min-h-[44px] max-sm:min-w-[44px]"
              >
                <MoreHorizontal aria-hidden="true" size={14} />
              </button>
            }
          >
            {entries.map((e) => (
              <DropdownMenuItem key={e.label} onSelect={e.run}>
                {e.label}
              </DropdownMenuItem>
            ))}
          </DropdownMenu>
        </div>
      </ContextMenu>
    </li>
  );
}
