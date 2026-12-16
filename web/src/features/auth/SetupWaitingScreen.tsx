import { useEffect, useState } from "react";
import { apiGet } from "@/api/client";
import { Skeleton } from "@/components/ui";
import type { AuthStatus } from "@/api/types";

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
    <main className="flex min-h-dvh items-center justify-center bg-bg p-6">
      <div className="w-[min(92vw,400px)] rounded-lg border border-border-subtle bg-bg-elev p-6 shadow-[var(--shadow-elev)]">
        <img
          src="/console-next/brand/logo-mono.svg"
          alt=""
          width={32}
          height={32}
          className="mb-4"
        />
        <h1 className="text-[18px] font-semibold text-text">
          Your installation is being set up
        </h1>
        <p className="mt-1 text-[13px] text-text-secondary" role="status">
          {status === "error"
            ? "Checking for setup completion failed; we will keep trying."
            : "An administrator is connecting the model provider. This page updates on its own."}
        </p>
        <div className="mt-5 flex flex-col gap-2">
          <Skeleton className="h-4 w-full" />
          <Skeleton className="h-4 w-2/3" />
        </div>
      </div>
    </main>
  );
}
