import { useQuery, useQueryClient } from "@tanstack/react-query";
import { lazy, Suspense, useEffect, useState, type ReactNode } from "react";
import { ApiError, apiGet } from "@/api/client";
import { connectEventStream } from "@/api/event-stream";
import { queryKeys } from "@/api/query-client";
import { Banner, Button, Skeleton, useToastStore } from "@/components/ui";
import { usePreferences } from "@/stores/preferences";
import { useAuth } from "./useAuth";
import type { AuthStatus, Capabilities } from "@/api/types";

// The gated screens load on demand: an authenticated install never pays
// for the sign-in forms, and a sign-in visit never pays for the wizard.
const RegisterScreen = lazy(() =>
  import("./AuthScreens").then((m) => ({ default: m.RegisterScreen })),
);
const LoginScreen = lazy(() =>
  import("./AuthScreens").then((m) => ({ default: m.LoginScreen })),
);
const ChangePasswordScreen = lazy(() =>
  import("./AuthScreens").then((m) => ({ default: m.ChangePasswordScreen })),
);
const RestrictedScreen = lazy(() =>
  import("./AuthScreens").then((m) => ({ default: m.RestrictedScreen })),
);
const SetupWizard = lazy(() =>
  import("./SetupWizard").then((m) => ({ default: m.SetupWizard })),
);
const SetupWaitingScreen = lazy(() =>
  import("./SetupWaitingScreen").then((m) => ({
    default: m.SetupWaitingScreen,
  })),
);

// The calm centered shell every gate screen waits behind its chunk.
function GateFallback() {
  return (
    <main className="flex min-h-dvh items-center justify-center bg-bg p-6">
      <div className="flex w-[min(92vw,400px)] flex-col gap-3 rounded-lg border border-border-subtle bg-bg-elev p-6">
        <Skeleton className="h-5 w-3/4" />
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-9 w-full" />
      </div>
    </main>
  );
}

// The single gate every console route passes through. It owns the order
// of the checks below and nothing else decides what an unauthenticated
// caller sees.
export function AuthGate({ children }: { children: ReactNode }) {
  const { auth, isLoading, error, refetch, isAdmin, username, logout } =
    useAuth();
  const queryClient = useQueryClient();
  const pushToast = useToastStore((s) => s.push);

  // "Skip to console" on the first-run wizard: the operator walks straight
  // into the shell and finishes setup later from System. The flag is
  // per-session state: a session end or a logout clears it so the next
  // sign-in meets the gate's real answer again.
  const [setupSkipped, setSetupSkipped] = useState(false);

  // The session ended while the console was open (the API client's 401
  // probe confirmed it): drop every cached read, ask the gate again, and
  // say why the user is back on a sign-in screen.
  useEffect(() => {
    const onExpired = (): void => {
      setSetupSkipped(false);
      queryClient.clear();
      void refetch();
      pushToast({
        tone: "info",
        message: "Your session has ended. Sign in again.",
      });
    };
    window.addEventListener("primer:session-expired", onExpired);
    return () =>
      window.removeEventListener("primer:session-expired", onExpired);
  }, [queryClient, refetch, pushToast]);

  // Ready-state side effects: the SSE stream (cleaned up on unmount), the
  // one-time capabilities warm, and the per-user theme restore. A skipped
  // setup counts as ready: the shell unlocks and the stream connects.
  const ready = isReady(auth, setupSkipped);
  useEffect(() => {
    if (!ready) return;
    const disconnect = connectEventStream(queryClient);
    return disconnect;
  }, [ready, queryClient]);

  useQuery({
    queryKey: queryKeys.capabilities,
    queryFn: ({ signal }) => apiGet<Capabilities>("/capabilities", { signal }),
    staleTime: Infinity,
    enabled: ready,
  });

  useEffect(() => {
    if (ready && username) {
      usePreferences.getState().restoreThemeFor(username);
    }
  }, [ready, username]);

  if (isLoading) {
    // Calm centered shell while the gate reads: no spinner flash.
    return (
      <main className="flex min-h-dvh items-center justify-center bg-bg p-6">
        <div className="flex w-[min(92vw,400px)] flex-col gap-3">
          <Skeleton className="h-8 w-8 rounded-lg" />
          <Skeleton className="h-5 w-3/4" />
          <Skeleton className="h-4 w-full" />
          <Skeleton className="h-9 w-full" />
        </div>
      </main>
    );
  }

  if (error) {
    const apiError = error instanceof ApiError ? error : null;
    const status = apiError?.status ?? 0;
    const retryable =
      status === 0 || status >= 500 || status === 408 || status === 429;
    return (
      <main className="flex min-h-dvh items-center justify-center bg-bg p-6">
        <div className="w-[min(92vw,440px)]">
          <Banner
            tone="danger"
            title={
              status === 0
                ? "Cannot reach the server"
                : status >= 500
                  ? "The server is not ready"
                  : "The server gave an unexpected answer"
            }
            requestId={apiError?.requestId ?? null}
            onRetry={retryable ? () => void refetch() : undefined}
          >
            <p className="mt-1">
              {retryable
                ? "Check your connection; the console retries on its own."
                : `It answered ${status}. Try again in a moment.`}
            </p>
          </Banner>
        </div>
      </main>
    );
  }

  if (!auth) {
    // The query resolved to nothing: treat as the unreachable case.
    return (
      <main className="flex min-h-dvh items-center justify-center bg-bg p-6">
        <div className="w-[min(92vw,400px)] rounded-lg border border-border-subtle bg-bg-elev p-6 shadow-[var(--shadow-elev)]">
          <h1 className="text-[18px] font-semibold text-text">
            Cannot reach the server
          </h1>
          <p className="mt-1 text-[13px] text-text-secondary">
            Check your connection and try again.
          </p>
          <div className="mt-4">
            <Button variant="secondary" onClick={() => void refetch()}>
              Try again
            </Button>
          </div>
        </div>
      </main>
    );
  }

  // The gate order, in the server's own terms: an authenticated session
  // goes straight to the install's state (forced rotation, restricted,
  // first-run setup). Auth-disabled installs are authenticated with no
  // account yet, and the register route refuses when auth is disabled, so
  // they must never meet the register screen. Only an unauthenticated
  // caller is asked for an account: no account yet -> register; otherwise
  // login. (The legacy gate orders the same way; ui/components/auth.jsx.)
  if (auth.authenticated) {
    if (auth.must_change_password) {
      return (
        <Suspense fallback={<GateFallback />}>
          <ChangePasswordScreen onDone={() => void refetch()} />
        </Suspense>
      );
    }
    if (auth.role === "restricted") {
      return (
        <Suspense fallback={<GateFallback />}>
          <RestrictedScreen
            auth={auth}
            onLogout={() => {
              setSetupSkipped(false);
              void logout();
            }}
          />
        </Suspense>
      );
    }
    if (!auth.setup_complete && !setupSkipped) {
      return isAdmin ? (
        <Suspense fallback={<GateFallback />}>
          <SetupShell>
            <SetupWizard
              onComplete={() => void refetch()}
              onSkip={() => setSetupSkipped(true)}
            />
          </SetupShell>
        </Suspense>
      ) : (
        <Suspense fallback={<GateFallback />}>
          <SetupWaitingScreen onDone={() => void refetch()} />
        </Suspense>
      );
    }
    return <>{children}</>;
  }
  if (!auth.has_user) {
    return (
      <Suspense fallback={<GateFallback />}>
        <RegisterScreen onDone={() => void refetch()} />
      </Suspense>
    );
  }
  return (
    <Suspense fallback={<GateFallback />}>
      <LoginScreen onDone={() => void refetch()} />
    </Suspense>
  );
}

// The setup wizard lives inside the shared auth card chrome.
function SetupShell({ children }: { children: ReactNode }) {
  return (
    <main className="flex min-h-dvh items-center justify-center bg-bg p-6">
      <div className="w-[min(92vw,440px)] rounded-lg border border-border-subtle bg-bg-elev p-6 shadow-[var(--shadow-elev)]">
        <img
          src="/console-next/brand/logo-mono.svg"
          alt=""
          width={32}
          height={32}
          className="mb-4"
        />
        <h1 className="text-[18px] font-semibold text-text">
          Finish setting up this installation
        </h1>
        <p className="mt-1 text-[13px] text-text-secondary">
          Two short steps stand between you and the console.
        </p>
        <div className="mt-5">{children}</div>
      </div>
    </main>
  );
}

// The gate is satisfied when a session exists, no forced rotation is
// pending, the role is not restricted, and setup is complete (or the
// operator skipped it: the shell unlocks and setup waits for later).
function isReady(auth: AuthStatus | null, setupSkipped = false): boolean {
  return Boolean(
    auth?.authenticated &&
      !auth.must_change_password &&
      auth.role !== "restricted" &&
      (auth.setup_complete || setupSkipped),
  );
}
