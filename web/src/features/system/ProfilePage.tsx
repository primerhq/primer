import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiDelete, apiGet, apiPost, readRefusal } from "@/api/client";
import { Button, FormField, Input, Skeleton } from "@/components/ui";
import { useAuth } from "@/features/auth/useAuth";
import { ThemeSwitcher } from "@/features/shell/ThemeSwitcher";
import { notifyError, notifySuccess } from "@/lib/notify";
import { AllowedPages } from "./AllowedPages";

interface SsoIdentity {
  id?: string;
  provider_name?: string;
  subject?: string;
  email?: string | null;
  created_at?: string;
}

export function ProfilePage() {
  const { auth, isAdmin, role, username, logout, logoutAll } = useAuth();
  const queryClient = useQueryClient();

  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [pwError, setPwError] = useState<string | null>(null);
  const [pwBusy, setPwBusy] = useState(false);

  const identities = useQuery({
    queryKey: ["system", "sso-identities"],
    queryFn: ({ signal }) =>
      apiGet<SsoIdentity[]>("/auth/sso/identities", { signal }),
  });
  const [unlinkTarget, setUnlinkTarget] = useState<SsoIdentity | null>(null);

  const changePassword = async () => {
    setPwError(null);
    setPwBusy(true);
    try {
      await apiPost("/auth/change-password", {
        current_password: currentPassword,
        new_password: newPassword,
      });
      notifySuccess("Password changed");
      setCurrentPassword("");
      setNewPassword("");
    } catch (err) {
      setPwError(readRefusal(err, "Could not change the password").message);
    } finally {
      setPwBusy(false);
    }
  };

  const unlink = async () => {
    if (!unlinkTarget?.id) return;
    try {
      await apiDelete(
        `/auth/sso/identities/${encodeURIComponent(unlinkTarget.id)}`,
      );
      notifySuccess("Account unlinked");
      setUnlinkTarget(null);
      await queryClient.invalidateQueries({
        queryKey: ["system", "sso-identities"],
      });
    } catch (err) {
      notifyError(err, "Could not unlink the account");
    }
  };

  return (
    <div className="flex max-w-[52ch] flex-col gap-6">
      <div>
        <h1 className="text-[18px] font-semibold text-text">Profile</h1>
        <p className="mt-1 text-[14px] text-text-secondary">
          Your account on this installation.
        </p>
      </div>

      <dl className="flex flex-col gap-3 rounded-lg border border-border-subtle bg-bg-elev p-4">
        <div className="flex items-center justify-between gap-4">
          <dt className="text-[13px] text-text-muted">Username</dt>
          <dd className="text-[14px] text-text">{username ?? "-"}</dd>
        </div>
        <div className="flex items-center justify-between gap-4">
          <dt className="text-[13px] text-text-muted">Role</dt>
          <dd className="text-[14px] text-text">
            {isAdmin ? "Administrator" : (role ?? "-")}
          </dd>
        </div>
        <div className="flex items-center justify-between gap-4">
          <dt className="text-[13px] text-text-muted">Sign-in method</dt>
          <dd className="text-[14px] text-text">
            {auth?.sign_in_method ?? "-"}
          </dd>
        </div>
      </dl>

      <section className="rounded-lg border border-border-subtle bg-bg-elev p-4">
        <h2 className="text-[15px] font-semibold text-text">Change password</h2>
        <div className="mt-3 flex flex-col gap-3">
          <FormField label="Current password" required>
            <Input
              type="password"
              autoComplete="current-password"
              value={currentPassword}
              onChange={(e) => setCurrentPassword(e.target.value)}
            />
          </FormField>
          <FormField label="New password" required>
            <Input
              type="password"
              autoComplete="new-password"
              value={newPassword}
              onChange={(e) => setNewPassword(e.target.value)}
            />
          </FormField>
          {pwError ? (
            <p role="alert" className="text-[13px] text-danger">
              {pwError}
            </p>
          ) : null}
          <div>
            <Button
              variant="primary"
              size="sm"
              busy={pwBusy}
              disabled={!currentPassword || !newPassword}
              onClick={changePassword}
            >
              Change password
            </Button>
          </div>
        </div>
      </section>

      <section className="rounded-lg border border-border-subtle bg-bg-elev p-4">
        <h2 className="text-[15px] font-semibold text-text">Linked accounts</h2>
        {identities.isLoading ? (
          <Skeleton className="mt-3 h-16 w-full" />
        ) : (identities.data ?? []).length === 0 ? (
          <p className="mt-3 text-[13px] text-text-muted">
            No linked sign-in accounts.
          </p>
        ) : (
          <ul aria-label="Linked accounts" className="mt-3 flex flex-col gap-1">
            {(identities.data ?? []).map((identity) => (
              <li
                key={String(identity.id ?? "")}
                className="flex items-center gap-3 rounded-md border border-border-subtle bg-bg-1 px-3 py-2"
              >
                <div className="min-w-0 flex-1">
                  <span className="text-[14px] text-text">
                    {identity.provider_name}
                  </span>
                  <span className="ml-2 text-[13px] text-text-muted">
                    {identity.email || identity.subject}
                  </span>
                </div>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => setUnlinkTarget(identity)}
                >
                  Unlink
                </Button>
              </li>
            ))}
          </ul>
        )}
      </section>

      <AllowedPages />

      <div className="flex flex-col gap-2">
        <p className="text-[13px] font-medium text-text">Theme</p>
        <ThemeSwitcher />
      </div>

      <div className="flex gap-2">
        <Button variant="secondary" onClick={() => void logout()}>
          Log out
        </Button>
        <Button variant="ghost" onClick={() => void logoutAll()}>
          Sign out everywhere
        </Button>
      </div>

      {unlinkTarget ? (
        <div
          className="fixed inset-0 z-[var(--z-modal)] flex items-center justify-center bg-[var(--scrim)] p-4"
          role="dialog"
          aria-modal="true"
        >
          <div className="w-[min(92vw,420px)] rounded-lg border border-border-subtle bg-bg-elev p-5">
            <p className="text-[15px] font-semibold text-text">
              Unlink {unlinkTarget.provider_name}?
            </p>
            <p className="mt-1 text-[13px] text-text-secondary">
              You will no longer be able to sign in with this account.
            </p>
            <div className="mt-4 flex justify-end gap-2">
              <Button variant="ghost" onClick={() => setUnlinkTarget(null)}>
                Cancel
              </Button>
              <Button variant="danger" onClick={unlink}>
                Unlink
              </Button>
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}
