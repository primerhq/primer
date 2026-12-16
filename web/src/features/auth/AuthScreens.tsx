import { zodResolver } from "@hookform/resolvers/zod";
import { useQuery } from "@tanstack/react-query";
import { useState, type ReactNode } from "react";
import { useForm } from "react-hook-form";
import { z } from "zod";
import { apiGet, apiPost, readRefusal } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import { Button, FormField, Input } from "@/components/ui";
import type { AuthStatus, SsoProvider } from "@/api/types";

// The centered card every auth screen lives in: brand, heading, one line
// of guidance, then the form.
export function AuthCard({
  heading,
  guidance,
  children,
}: {
  heading: string;
  guidance: ReactNode;
  children: ReactNode;
}) {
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
        <h1 className="text-[18px] font-semibold text-text">{heading}</h1>
        <p className="mt-1 text-[13px] text-text-secondary">{guidance}</p>
        <div className="mt-5">{children}</div>
      </div>
    </main>
  );
}

// Server rules mirrored client-side so a bad value is named next to its
// field before a request, not as a banner after one (parity: ui/auth.jsx).
const USERNAME_RE = /^[a-z0-9_.-]{1,64}$/;
const MIN_PASSWORD = 8;

const registerSchema = z
  .object({
    username: z
      .string()
      .min(1, "Username is required")
      .regex(
        USERNAME_RE,
        "Use 1-64 characters: lowercase letters, digits, dot, underscore or dash",
      ),
    password: z
      .string()
      .min(
        MIN_PASSWORD,
        `Password must have at least ${MIN_PASSWORD} characters`,
      ),
    confirm: z.string(),
  })
  .refine((v) => v.password === v.confirm, {
    path: ["confirm"],
    message: "Passwords do not match",
  });

export function RegisterScreen({ onDone }: { onDone: () => void }) {
  const [serverError, setServerError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const form = useForm<z.infer<typeof registerSchema>>({
    resolver: zodResolver(registerSchema),
    defaultValues: { username: "", password: "", confirm: "" },
  });

  const submit = form.handleSubmit((values) => {
    setServerError(null);
    setBusy(true);
    apiPost("/auth/register", {
      username: values.username.trim().toLowerCase(),
      password: values.password,
    })
      .then(onDone)
      .catch((err: unknown) => setServerError(readRefusal(err).message))
      .finally(() => setBusy(false));
  });

  return (
    <AuthCard
      heading="Create your operator account"
      guidance="This is the first account on this installation. It gets full administrator access."
    >
      <form onSubmit={submit} className="flex flex-col gap-4" noValidate>
        <FormField
          label="Username"
          required
          error={form.formState.errors.username?.message}
        >
          <Input
            autoComplete="username"
            placeholder="operator"
            {...form.register("username")}
          />
        </FormField>
        <FormField
          label="Password"
          required
          error={form.formState.errors.password?.message}
        >
          <Input
            type="password"
            autoComplete="new-password"
            {...form.register("password")}
          />
        </FormField>
        <FormField
          label="Confirm password"
          required
          error={form.formState.errors.confirm?.message}
        >
          <Input
            type="password"
            autoComplete="new-password"
            {...form.register("confirm")}
          />
        </FormField>
        {serverError ? (
          <p role="alert" className="text-[13px] text-danger">
            {serverError}
          </p>
        ) : null}
        <Button type="submit" variant="primary" busy={busy}>
          Create account
        </Button>
      </form>
    </AuthCard>
  );
}

const loginSchema = z.object({
  username: z.string().min(1, "Username is required"),
  password: z.string().min(1, "Password is required"),
});

export function LoginScreen({ onDone }: { onDone: () => void }) {
  const [serverError, setServerError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const form = useForm<z.infer<typeof loginSchema>>({
    resolver: zodResolver(loginSchema),
    defaultValues: { username: "", password: "" },
  });

  // SSO buttons only when the deployment actually offers them.
  const sso = useQuery({
    queryKey: queryKeys.sso,
    queryFn: ({ signal }) =>
      apiGet<SsoProvider[]>("/auth/sso/providers", { signal }),
    staleTime: 60_000,
  });
  const providers = sso.data ?? [];

  const submit = form.handleSubmit((values) => {
    setServerError(null);
    setBusy(true);
    apiPost("/auth/login", {
      username: values.username.trim().toLowerCase(),
      password: values.password,
    })
      .then(onDone)
      .catch((err: unknown) => setServerError(readRefusal(err).message))
      .finally(() => setBusy(false));
  });

  return (
    <AuthCard
      heading="Sign in"
      guidance="Use your operator account to continue."
    >
      <form onSubmit={submit} className="flex flex-col gap-4" noValidate>
        <FormField
          label="Username"
          required
          error={form.formState.errors.username?.message}
        >
          <Input autoComplete="username" {...form.register("username")} />
        </FormField>
        <FormField
          label="Password"
          required
          error={form.formState.errors.password?.message}
        >
          <Input
            type="password"
            autoComplete="current-password"
            {...form.register("password")}
          />
        </FormField>
        {serverError ? (
          <p role="alert" className="text-[13px] text-danger">
            {serverError}
          </p>
        ) : null}
        <Button type="submit" variant="primary" busy={busy}>
          Sign in
        </Button>
      </form>
      {providers.length > 0 ? (
        <div className="mt-5 flex flex-col gap-2 border-t border-border-subtle pt-4">
          <p className="text-[12px] text-text-muted">
            Or continue with single sign-on
          </p>
          {providers.map((p) => (
            <Button
              key={p.id}
              variant="secondary"
              onClick={() => {
                window.location.assign(
                  `/v1/auth/sso/${encodeURIComponent(p.id)}/login`,
                );
              }}
            >
              {p.name}
            </Button>
          ))}
        </div>
      ) : null}
    </AuthCard>
  );
}

const changePasswordSchema = z
  .object({
    current: z.string().min(1, "Current password is required"),
    next: z
      .string()
      .min(
        MIN_PASSWORD,
        `New password must have at least ${MIN_PASSWORD} characters`,
      ),
    confirm: z.string(),
  })
  .refine((v) => v.next === v.confirm, {
    path: ["confirm"],
    message: "Passwords do not match",
  });

export function ChangePasswordScreen({ onDone }: { onDone: () => void }) {
  const [serverError, setServerError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const form = useForm<z.infer<typeof changePasswordSchema>>({
    resolver: zodResolver(changePasswordSchema),
    defaultValues: { current: "", next: "", confirm: "" },
  });

  const submit = form.handleSubmit((values) => {
    setServerError(null);
    setBusy(true);
    apiPost("/auth/change-password", {
      current_password: values.current,
      new_password: values.next,
    })
      .then(onDone)
      .catch((err: unknown) => setServerError(readRefusal(err).message))
      .finally(() => setBusy(false));
  });

  return (
    <AuthCard
      heading="Change your password"
      guidance="An administrator asked you to pick a new password before using the console."
    >
      <form onSubmit={submit} className="flex flex-col gap-4" noValidate>
        <FormField
          label="Current password"
          required
          error={form.formState.errors.current?.message}
        >
          <Input
            type="password"
            autoComplete="current-password"
            {...form.register("current")}
          />
        </FormField>
        <FormField
          label="New password"
          required
          error={form.formState.errors.next?.message}
        >
          <Input
            type="password"
            autoComplete="new-password"
            {...form.register("next")}
          />
        </FormField>
        <FormField
          label="Confirm new password"
          required
          error={form.formState.errors.confirm?.message}
        >
          <Input
            type="password"
            autoComplete="new-password"
            {...form.register("confirm")}
          />
        </FormField>
        {serverError ? (
          <p role="alert" className="text-[13px] text-danger">
            {serverError}
          </p>
        ) : null}
        <Button type="submit" variant="primary" busy={busy}>
          Change password
        </Button>
      </form>
    </AuthCard>
  );
}

export function RestrictedScreen({
  auth,
  onLogout,
}: {
  auth: AuthStatus;
  onLogout: () => void;
}) {
  return (
    <AuthCard
      heading="Your access is being set up"
      guidance={
        <>
          Your account ({auth.username ?? "signed in"}) holds restricted access
          right now. An administrator can raise it to full access.
        </>
      }
    >
      <Button variant="secondary" onClick={onLogout}>
        Log out
      </Button>
    </AuthCard>
  );
}
