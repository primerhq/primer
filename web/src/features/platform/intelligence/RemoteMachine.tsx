import { type ReactNode, useEffect, useId, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { apiDelete, apiGet, apiPost, readRefusal } from "@/api/client";
import type { components } from "@/api/schema";
import type { PageResp } from "@/api/types";
import {
  Banner,
  Button,
  Dialog,
  Input,
  Sheet,
  Skeleton,
} from "@/components/ui";
import { formatClock } from "@/lib/format-date";
import { notifyError } from "@/lib/notify";
import { ConfirmDialog } from "../shared/ConfirmDialog";

// What GET /workspace_providers/{id}/machine and POST .../join_token answer.
type Machine = components["schemas"]["MachineResponse"];
type JoinToken = components["schemas"]["JoinTokenResponse"];

const INSTALL = 'uv tool install "primer-ai[runner]"';

const providerPath = (id: string) =>
  `/workspace_providers/${encodeURIComponent(id)}`;

const readMachine = (id: string, signal: AbortSignal) =>
  apiGet<Machine>(`${providerPath(id)}/machine`, { signal });

function statusSentence(machine: Machine): string {
  if (machine.status === "never_joined") return "Never joined.";
  const word = machine.status === "online" ? "Online" : "Offline";
  return machine.last_seen_at == null
    ? `${word}. It has never connected.`
    : `${word}. Last seen ${formatClock(machine.last_seen_at)}.`;
}

// What the sandbox the machine's runner reached means for local workspaces.
// The report holds the runner's own isolation level; an unknown or absent
// level shows no line. A privileged template runs without the sandbox, and
// container and Kubernetes workspaces do not use it.
function sandboxNote(level: string | null | undefined): string | null {
  switch (level) {
    case "sandbox-exec":
      return "Local workspaces run in the macOS sandbox, unless the template is privileged.";
    case "bwrap":
      return "Local workspaces run in a bubblewrap sandbox, unless the template is privileged.";
    case "unavailable":
      return "No sandbox: local workspaces need a privileged template.";
    default:
      return null;
  }
}

// primer-runner takes https, or http only for the computer it runs on.
function addressNote(): string | null {
  const { protocol, hostname } = window.location;
  if (
    hostname === "localhost" ||
    hostname === "[::1]" ||
    hostname.startsWith("127.")
  ) {
    return "This address works only on this computer. On another machine, use this server's https address.";
  }
  return protocol === "https:"
    ? null
    : "primer-runner needs https. Use this server's https address in the join command.";
}

function CopyButton({ text, what }: { text: string; what: string }) {
  const [copied, setCopied] = useState(false);
  // No clipboard outside https and localhost: the text stays selectable.
  if (navigator.clipboard == null) return null;
  return (
    <Button
      size="sm"
      variant="ghost"
      aria-label={`Copy ${what}`}
      onClick={() => {
        navigator.clipboard.writeText(text).then(
          () => setCopied(true),
          (err: unknown) => notifyError(err, `Could not copy the ${what}`),
        );
      }}
    >
      {copied ? "Copied" : "Copy"}
    </Button>
  );
}

function Command({
  step,
  what,
  command,
  note,
}: {
  step: string;
  what: string;
  command: string;
  note?: string | null;
}) {
  return (
    <li className="flex flex-col gap-1 text-[13px] text-text">
      <span>{step}</span>
      <div className="flex items-center gap-2">
        <code className="min-w-0 flex-1 break-words rounded-md border border-border-subtle bg-bg-1 px-2 py-1.5 font-mono text-[12px]">
          {command}
        </code>
        <CopyButton text={command} what={what} />
      </div>
      {note ? (
        <span className="text-[12px] text-text-muted">{note}</span>
      ) : null}
    </li>
  );
}

// The one place a join token is shown. It lives in this component's state and
// nowhere else, so closing the dialog drops it.
export function JoinDialog({
  providerId,
  onClose,
}: {
  providerId: string;
  onClose: () => void;
}) {
  const tokenId = useId();
  const [join, setJoin] = useState<JoinToken | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [asking, setAsking] = useState(false);
  const asked = useRef(false);

  const makeToken = async () => {
    setError(null);
    try {
      setJoin(
        await apiPost<JoinToken>(`${providerPath(providerId)}/join_token`, {}),
      );
    } catch (err) {
      setError(err);
    }
  };

  // Once per opening: a second token would cancel the first.
  // biome-ignore lint/correctness/useExhaustiveDependencies: runs when the dialog opens
  useEffect(() => {
    if (asked.current) return;
    asked.current = true;
    void makeToken();
  }, []);

  const machine = useQuery({
    // Keyed by the expiry, so a status read before this token was made is
    // never taken for a join. The token itself is in no key.
    queryKey: ["platform", "machine-join", providerId, join?.expires_at],
    queryFn: ({ signal }) => readMachine(providerId, signal),
    enabled: join != null,
    refetchInterval: (query) =>
      query.state.data?.status === "online" ? false : 3_000,
    retry: false,
    gcTime: 0,
  });
  const connected = machine.data?.status === "online";
  const waiting = join != null && !connected;

  useEffect(() => {
    if (!waiting) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [waiting]);

  const requestClose = () => (waiting ? setAsking(true) : onClose());

  let body: ReactNode;
  if (error != null) {
    body = (
      <Banner
        tone="danger"
        title={readRefusal(error).message}
        onRetry={() => void makeToken()}
      />
    );
  } else if (join == null) {
    body = <Skeleton className="h-40 w-full" />;
  } else {
    body = (
      <div className="flex flex-col gap-4">
        <ol className="flex flex-col gap-3">
          <Command
            step="1. Install on the machine"
            what="install command"
            command={INSTALL}
          />
          <Command
            step="2. Join it. It asks for the token below."
            what="join command"
            command={`primer-runner join ${window.location.origin}`}
            note={addressNote()}
          />
          <Command
            step="3. Start it"
            what="start command"
            command="primer-runner start"
          />
        </ol>
        <div className="flex flex-col gap-1">
          <label
            htmlFor={tokenId}
            className="text-[13px] font-medium text-text"
          >
            Join token
          </label>
          <div className="flex items-center gap-2">
            <Input
              id={tokenId}
              readOnly
              autoComplete="off"
              spellCheck={false}
              value={join.token}
              className="font-mono"
            />
            <CopyButton text={join.token} what="join token" />
          </div>
          <p className="text-[12px] text-text-muted">
            Shown once. It works once, until {formatClock(join.expires_at)}.
          </p>
        </div>
        <p role="status" className="text-[13px] font-medium text-text">
          {connected ? "Connected." : "Waiting for the machine to connect."}
        </p>
        {machine.isError && !connected ? (
          <p className="text-[12px] text-danger">
            Could not check the machine. Trying again.
          </p>
        ) : null}
      </div>
    );
  }

  return (
    <>
      <Dialog
        open
        onOpenChange={(open) => {
          if (!open) requestClose();
        }}
        title={
          machine.data
            ? `Join ${machine.data.machine_name}`
            : "Join this machine"
        }
      >
        {body}
        <div className="mt-4 flex justify-end">
          <Button variant="primary" onClick={requestClose}>
            Done
          </Button>
        </div>
      </Dialog>
      <ConfirmDialog
        open={asking}
        onOpenChange={setAsking}
        title="Close before the machine joins?"
        description="The token is shown once. If you close now, you will need a new one."
        confirmLabel="Close anyway"
        onConfirm={onClose}
      />
    </>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="flex flex-col gap-1.5">
      <h3 className="text-[13px] font-semibold text-text">{title}</h3>
      {children}
    </section>
  );
}

const empty = (text: string) => (
  <p className="text-[13px] text-text-muted">{text}</p>
);

type Pending =
  | { action: "token" }
  | { action: "disconnect" }
  | { action: "leftover"; id: string };

function confirmation(pending: Pending, name: string) {
  if (pending.action === "token") {
    return {
      title: "Make a new join token?",
      description: `${name} disconnects now and stays offline until it joins again with the new token.`,
      confirmLabel: "Make a new token",
    };
  }
  if (pending.action === "disconnect") {
    return {
      title: `Disconnect ${name}?`,
      description:
        "Its key is removed. Its workspaces stay on it, but nothing here can reach them until it joins again.",
      confirmLabel: "Disconnect",
    };
  }
  return {
    title: `Delete ${pending.id}?`,
    description: `This deletes the files of ${pending.id} on ${name}. It cannot be undone.`,
    confirmLabel: "Delete",
  };
}

// The machine behind a remote workspace provider: its state, what it can run,
// what is on it, and the two ways to take its key away.
export function MachineSheet({
  providerId,
  onClose,
  onJoinToken,
}: {
  providerId: string;
  onClose: () => void;
  onJoinToken: () => void;
}) {
  const queryClient = useQueryClient();
  const [pending, setPending] = useState<Pending | null>(null);
  const [busy, setBusy] = useState(false);
  const [refused, setRefused] = useState<unknown>(null);

  const machine = useQuery({
    queryKey: ["platform", "machine", providerId],
    queryFn: ({ signal }) => readMachine(providerId, signal),
    refetchInterval: 10_000,
  });
  const workspaces = useQuery({
    queryKey: ["platform", "machine-workspaces", providerId],
    queryFn: ({ signal }) =>
      apiPost<PageResp<{ id: string }>>(
        "/workspaces/find",
        {
          predicate: {
            kind: "predicate",
            left: { kind: "field", name: "provider_id" },
            op: "=",
            right: { kind: "value", value: providerId },
          },
          page: { kind: "offset", offset: 0, length: 100 },
        },
        { signal },
      ),
  });

  const data = machine.data;
  const name = data?.machine_name ?? "The machine";
  const leftovers = data?.leftovers ?? [];
  // The line is about local workspaces, so it is shown only when the machine
  // can run them now; when it cannot, "What it can run" says why.
  const runsLocal = (data?.report?.kinds ?? []).some(
    (k) => k.kind === "local" && k.available,
  );
  const sandboxLine = runsLocal ? sandboxNote(data?.report?.sandbox) : null;

  const ask = (next: Pending) => {
    setRefused(null);
    setPending(next);
  };

  const confirm = async () => {
    if (pending == null) return;
    if (pending.action === "token") {
      setPending(null);
      onJoinToken();
      return;
    }
    const path = `${providerPath(providerId)}/machine`;
    setBusy(true);
    setRefused(null);
    try {
      await apiDelete(
        pending.action === "disconnect"
          ? path
          : `${path}/leftovers/${encodeURIComponent(pending.id)}`,
      );
      await queryClient.invalidateQueries({
        queryKey: ["platform", "machine", providerId],
      });
      setPending(null);
    } catch (err) {
      setRefused(err);
    } finally {
      setBusy(false);
    }
  };

  let body: ReactNode;
  if (machine.isPending) {
    body = <Skeleton className="h-48 w-full" />;
  } else if (data == null) {
    body = (
      <Banner
        tone="danger"
        title={readRefusal(machine.error).message}
        onRetry={() => void machine.refetch()}
      />
    );
  } else {
    body = (
      <div className="flex flex-col gap-5">
        {machine.isError ? (
          <Banner
            tone="warn"
            title="Could not refresh. This is the last answer."
          />
        ) : null}
        <div className="flex flex-col gap-1">
          <p className="text-[14px] font-medium text-text">
            {statusSentence(data)}
          </p>
          <p className="text-[13px] text-text-secondary">
            Anyone who may use this machine can run commands on it.
          </p>
        </div>
        {data.report == null ? (
          empty("The machine has not reported anything yet.")
        ) : (
          <>
            <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-[13px]">
              <dt className="text-text-muted">System</dt>
              <dd className="text-text">
                {data.report.os}, {data.report.arch}
              </dd>
              <dt className="text-text-muted">Runner version</dt>
              <dd className="text-text">{data.report.runner_version}</dd>
              {sandboxLine != null ? (
                <>
                  <dt className="text-text-muted">Sandbox</dt>
                  <dd className="text-text">{sandboxLine}</dd>
                </>
              ) : null}
              {data.post_quantum_key === false ? (
                <>
                  <dt className="text-text-muted">Key</dt>
                  <dd className="text-text">
                    An older kind. Update primer-runner on the machine and start
                    it again to replace it.
                  </dd>
                </>
              ) : null}
            </dl>
            <Section title="What it can run">
              <ul className="flex flex-col gap-1 text-[13px]">
                {(data.report.kinds ?? []).map((k) => (
                  <li key={k.kind} className="flex gap-3">
                    <span className="w-24 shrink-0 text-text">{k.kind}</span>
                    <span className="text-text-muted">
                      {k.available
                        ? k.reason
                          ? `Available: ${k.reason}`
                          : "Available"
                        : (k.reason ?? "Unavailable")}
                    </span>
                  </li>
                ))}
              </ul>
            </Section>
          </>
        )}
        <Section title="Workspaces">
          {workspaces.isPending ? (
            <Skeleton className="h-6 w-full" />
          ) : workspaces.isError ? (
            <Banner
              tone="danger"
              title={readRefusal(workspaces.error).message}
              onRetry={() => void workspaces.refetch()}
            />
          ) : workspaces.data.items.length === 0 ? (
            empty("No workspaces on this machine.")
          ) : (
            <ul className="flex flex-col gap-1 text-[13px]">
              {workspaces.data.items.map((w) => (
                <li key={w.id}>
                  <Link
                    to={`/studio/w/${encodeURIComponent(w.id)}`}
                    className="text-accent underline"
                  >
                    {w.id}
                  </Link>
                </li>
              ))}
            </ul>
          )}
          {(workspaces.data?.total ?? 0) >
          (workspaces.data?.items.length ?? 0) ? (
            <p className="text-[12px] text-text-muted">
              Showing the first {workspaces.data?.items.length} of{" "}
              {workspaces.data?.total}.
            </p>
          ) : null}
        </Section>
        <Section title="Left on the machine">
          {leftovers.length === 0 ? (
            empty("Nothing left behind.")
          ) : (
            <ul className="flex flex-col gap-1 text-[13px]">
              {leftovers.map((id) => (
                <li
                  key={id}
                  className="flex items-center justify-between gap-3"
                >
                  <span className="min-w-0 break-all text-text">{id}</span>
                  <Button
                    size="sm"
                    variant="ghost"
                    aria-label={`Delete ${id}`}
                    onClick={() => ask({ action: "leftover", id })}
                  >
                    Delete
                  </Button>
                </li>
              ))}
            </ul>
          )}
        </Section>
        <div className="flex flex-wrap gap-2">
          <Button
            variant="secondary"
            onClick={() =>
              // Nothing to disconnect before the first join.
              data.status === "never_joined"
                ? onJoinToken()
                : ask({ action: "token" })
            }
          >
            New join token
          </Button>
          {data.status === "never_joined" ? null : (
            <Button
              variant="danger"
              onClick={() => ask({ action: "disconnect" })}
            >
              Disconnect this machine
            </Button>
          )}
        </div>
      </div>
    );
  }

  return (
    <>
      <Sheet
        open
        onOpenChange={(open) => {
          if (!open) onClose();
        }}
        title={data?.machine_name ?? "Machine"}
        width={560}
      >
        {body}
      </Sheet>
      {pending != null ? (
        <ConfirmDialog
          open
          onOpenChange={(open) => {
            if (!open) setPending(null);
          }}
          {...confirmation(pending, name)}
          busy={busy}
          error={refused}
          onConfirm={() => void confirm()}
        />
      ) : null}
    </>
  );
}
