import { useEffect, useState } from "react";
import { apiGet } from "@/api/client";
import { Skeleton } from "@/components/ui";
import type { AuthStatus } from "@/api/types";
import { AuthCard } from "./AuthScreens";

// Shown to a non-admin while the installation is still being set up by
// the operator: a calm status line that re-reads the gate every 15s.
export function SetupWaitingScreen({ onDone }: { onDone: () => void }) {
  const [status, setStatus] = useState<"waiting" | "ready" | "error">(
    "waiting",
  );

  useEffect(() => {
    let alive = true;
    const poll = async (): Promise<void> => {
      try {
        const auth = await apiGet<AuthStatus>("/auth/status");
        if (!alive) return;
        if (auth.setup_complete) {
          setStatus("ready");
          onDone();
        } else {
          setStatus("waiting");
        }
      } catch {
        if (alive) setStatus("error");
      }
    };
    void poll();
    const timer = setInterval(poll, 15_000);
    return () => {
      alive = false;
      clearInterval(timer);
    };
  }, [onDone]);

  return (
    <AuthCard
      heading="Your installation is being set up"
      guidance={
        <span role="status">
          {status === "error"
            ? "Checking for setup completion failed; we will keep trying."
            : "An administrator is connecting the model provider. This page updates on its own."}
        </span>
      }
    >
      <div className="flex flex-col gap-2">
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-2/3" />
      </div>
    </AuthCard>
  );
}
