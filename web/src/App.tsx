import { useEffect, useState } from "react";
import { Button } from "@/components/ui/Button";
import { Dialog } from "@/components/ui/Dialog";
import { Tab, TabPanel, Tabs, TabsList } from "@/components/ui/Tabs";
import { ToastHost, useToastStore } from "@/components/ui/Toast";
import { fetchConsoleConfig, type ConsoleConfig } from "@/api/client";
import { connectEventStream, useEventStreamStore } from "@/api/event-stream";
import { queryClient } from "@/api/query-client";

type ThemeChoice = "light" | "dark" | "system";

function readStoredTheme(): ThemeChoice {
  try {
    const raw = window.localStorage.getItem("primer.tweaks");
    const theme = raw ? (JSON.parse(raw) as { theme?: string }).theme : null;
    return theme === "light" || theme === "dark" ? theme : "system";
  } catch {
    return "system";
  }
}

function applyTheme(choice: ThemeChoice): void {
  const resolved =
    choice === "system"
      ? window.matchMedia("(prefers-color-scheme: light)").matches
        ? "light"
        : "dark"
      : choice;
  document.documentElement.setAttribute("data-theme", resolved);
  window.localStorage.setItem(
    "primer.tweaks",
    JSON.stringify({ theme: choice }),
  );
}

// Milestone 0B boot smoke page: theme toggle, SSE status, server config and
// a tiny interactive preview of the core primitives.
export function App() {
  const [theme, setTheme] = useState<ThemeChoice>(readStoredTheme);
  const [config, setConfig] = useState<ConsoleConfig | null>(null);
  const [configError, setConfigError] = useState<string | null>(null);
  const [dialogOpen, setDialogOpen] = useState(false);
  const [tab, setTab] = useState("one");
  const streamStatus = useEventStreamStore((s) => s.status);
  const lastEventId = useEventStreamStore((s) => s.lastEventId);
  const pushToast = useToastStore((s) => s.push);

  useEffect(() => {
    const disconnect = connectEventStream(queryClient);
    return disconnect;
  }, []);

  useEffect(() => {
    let alive = true;
    fetchConsoleConfig()
      .then((c) => {
        if (alive) setConfig(c);
      })
      .catch((e: unknown) => {
        if (alive) {
          setConfigError(e instanceof Error ? e.message : String(e));
        }
      });
    return () => {
      alive = false;
    };
  }, []);

  return (
    <main className="mx-auto flex max-w-3xl flex-col gap-6 p-6">
      <header className="flex items-center justify-between gap-4">
        <h1 className="text-[18px] font-semibold">
          Primer Console Next (0B smoke)
        </h1>
        <fieldset className="m-0 flex gap-1 border-0 p-0" aria-label="Theme">
          {(["light", "dark", "system"] as const).map((choice) => (
            <Button
              key={choice}
              size="sm"
              variant={theme === choice ? "primary" : "secondary"}
              onClick={() => {
                setTheme(choice);
                applyTheme(choice);
              }}
            >
              {choice === "system"
                ? "System"
                : choice === "light"
                  ? "Light"
                  : "Dark"}
            </Button>
          ))}
        </fieldset>
      </header>

      <section className="flex flex-col gap-2" aria-label="Stream status">
        <h2 className="text-[15px] font-medium">SSE event stream</h2>
        <p className="text-[13px] text-text-secondary">
          Status:{" "}
          <span
            className={
              streamStatus === "live"
                ? "text-success"
                : streamStatus === "offline"
                  ? "text-danger"
                  : "text-warn"
            }
          >
            {streamStatus}
          </span>
          {" (last event id: "}
          <span className="tabular">{lastEventId ?? "-"}</span>
          {")"}
        </p>
      </section>

      <section className="flex flex-col gap-2" aria-label="Server config">
        <h2 className="text-[15px] font-medium">Server config</h2>
        {config ? (
          <p className="font-mono text-[13px] text-text-secondary">
            version {config.version} / docs {config.docs_url}
          </p>
        ) : configError ? (
          <p className="text-[13px] text-warn">
            config.json unavailable: {configError}
          </p>
        ) : (
          <p className="text-[13px] text-text-muted">loading...</p>
        )}
      </section>

      <section className="flex flex-col gap-3" aria-label="Primitives preview">
        <h2 className="text-[15px] font-medium">Primitives</h2>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="primary"
            onClick={() =>
              pushToast({ tone: "success", message: "Toast sent" })
            }
          >
            Primary
          </Button>
          <Button variant="secondary" onClick={() => setDialogOpen(true)}>
            Open dialog
          </Button>
          <Button
            variant="ghost"
            onClick={() =>
              pushToast({
                tone: "error",
                message: "Something failed",
                requestId: "req-demo-0001",
              })
            }
          >
            Error toast
          </Button>
          <Button variant="danger" busy>
            Busy
          </Button>
        </div>
        <Tabs value={tab} onValueChange={setTab}>
          <TabsList>
            <Tab value="one">One</Tab>
            <Tab value="two">Two</Tab>
          </TabsList>
          <TabPanel value="one">Panel one.</TabPanel>
          <TabPanel value="two">Panel two.</TabPanel>
        </Tabs>
      </section>

      <Dialog
        open={dialogOpen}
        onOpenChange={setDialogOpen}
        title="Smoke dialog"
        description="Escape or the X closes this; focus returns to the trigger."
      >
        <p className="text-[13px] text-text-secondary">
          If you can read this, the Radix dialog wiring works.
        </p>
      </Dialog>

      <ToastHost />
    </main>
  );
}
