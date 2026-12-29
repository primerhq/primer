import { zodResolver } from "@hookform/resolvers/zod";
import { useQuery } from "@tanstack/react-query";
import { forwardRef, useState, type ReactNode } from "react";
import { Eye, EyeOff } from "lucide-react";
import { useForm } from "react-hook-form";
import { z } from "zod";
import { apiGet, apiPost, readRefusal } from "@/api/client";
import { queryKeys } from "@/api/query-client";
import {
  BrandLogo,
  Button,
  FormField,
  Input,
  type InputProps,
} from "@/components/ui";
import { cn } from "@/lib/cn";
import { AuthStage } from "./AuthStage";
import { readReturnTo } from "./return-to";
import type { AuthStatus, SsoProvider } from "@/api/types";

// The centered card every auth screen lives in: brand, heading, one line
// of guidance, then the form.
export function AuthCard({
  heading,
  guidance,
  children,
  maxWidth,
}: {
  heading: string;
  guidance: ReactNode;
  children: ReactNode;
  maxWidth?: "416px" | "440px";
}) {
  return (
    <AuthStage maxWidth={maxWidth}>
      <div className="primer-auth-stagger-1 mb-5 flex items-center gap-2.5">
        <span className="flex h-9 w-9 items-center justify-center rounded-lg border border-border-subtle bg-bg-2/80 shadow-[var(--shadow-sm)]">
          <BrandLogo size={22} className="primer-auth-logo" />
        </span>
        <span className="flex flex-col">
          <span className="text-[14px] font-semibold tracking-tight text-text">
            Primer
          </span>
          <span className="font-mono text-[10px] tracking-[0.08em] text-text-muted uppercase">
            Control Plane
          </span>
        </span>
      </div>
      <div className="primer-auth-stagger-1">
        <h1 className="text-[20px] font-semibold tracking-tight text-text">
          {heading}
        </h1>
        <p className="mt-1 text-[13px] leading-relaxed text-text-secondary">
          {guidance}
        </p>
      </div>
      <div className="primer-auth-stagger-2 mt-6">{children}</div>
    </AuthStage>
  );
}

const PasswordInput = forwardRef<HTMLInputElement, InputProps>(
  function PasswordInput({ className, ...rest }, ref) {
    const [visible, setVisible] = useState(false);
    return (
      <div className="relative">
        <Input
          ref={ref}
          {...rest}
          type={visible ? "text" : "password"}
          className={cn("pr-10", className)}
        />
        <button
          type="button"
          onClick={() => setVisible((value) => !value)}
          aria-label={visible ? "Hide password" : "Show password"}
          aria-pressed={visible}
          className="absolute inset-y-0 right-0 flex w-10 items-center justify-center rounded-r-md text-text-muted transition-colors hover:text-text"
        >
          {visible ? (
            <EyeOff size={15} aria-hidden="true" />
          ) : (
            <Eye size={15} aria-hidden="true" />
          )}
        </button>
      </div>
    );
  },
);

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
          <PasswordInput
            autoComplete="new-password"
            {...form.register("password")}
          />
        </FormField>
        <FormField
          label="Confirm password"
          required
          error={form.formState.errors.confirm?.message}
        >
          <PasswordInput
            autoComplete="new-password"
            {...form.register("confirm")}
          />
        </FormField>
        {serverError ? (
          <div
            role="alert"
            className="primer-auth-shake rounded-md border border-danger/30 bg-danger-dim px-3 py-2 text-[13px] text-danger"
          >
            {serverError}
          </div>
        ) : null}
        <Button
          type="submit"
          variant="primary"
          busy={busy}
          className="mt-1 w-full"
        >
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
          <PasswordInput
            autoComplete="current-password"
            {...form.register("password")}
          />
        </FormField>
        {serverError ? (
          <div
            role="alert"
            className="primer-auth-shake rounded-md border border-danger/30 bg-danger-dim px-3 py-2 text-[13px] text-danger"
          >
            {serverError}
          </div>
        ) : null}
        <Button
          type="submit"
          variant="primary"
          busy={busy}
          className="mt-1 w-full"
        >
          Sign in
        </Button>
      </form>
      {providers.length > 0 ? (
        <div className="primer-auth-stagger-3 mt-5 flex flex-col gap-2 border-t border-border-subtle pt-4">
          <p className="text-[12px] text-text-muted">
            Or continue with single sign-on
          </p>
          {providers.map((p) => (
            <Button
              key={p.id}
              variant="secondary"
              onClick={() => {
                const target = `/v1/auth/sso/${encodeURIComponent(p.id)}/login`;
                const returnTo = readReturnTo();
                window.location.assign(
                  returnTo === null
                    ? target
                    : `${target}?return_to=${encodeURIComponent(returnTo)}`,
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
          <PasswordInput
            autoComplete="current-password"
            {...form.register("current")}
          />
        </FormField>
        <FormField
          label="New password"
          required
          error={form.formState.errors.next?.message}
        >
          <PasswordInput
            autoComplete="new-password"
            {...form.register("next")}
          />
        </FormField>
        <FormField
          label="Confirm new password"
          required
          error={form.formState.errors.confirm?.message}
        >
          <PasswordInput
            autoComplete="new-password"
            {...form.register("confirm")}
          />
        </FormField>
        {serverError ? (
          <div
            role="alert"
            className="primer-auth-shake rounded-md border border-danger/30 bg-danger-dim px-3 py-2 text-[13px] text-danger"
          >
            {serverError}
          </div>
        ) : null}
        <Button
          type="submit"
          variant="primary"
          busy={busy}
          className="mt-1 w-full"
        >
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
