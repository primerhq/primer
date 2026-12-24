import { useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  apiDelete,
  apiGet,
  apiPatch,
  apiPost,
  readRefusal,
} from "@/api/client";
import { UNANNOUNCED_POLL_MS } from "@/api/event-stream";
import {
  Badge,
  Button,
  Dialog,
  FormField,
  Input,
  Select,
  Switch,
} from "@/components/ui";
import { ConfirmDialog, EntityListPage } from "@/features/platform/shared";
import { notifyError, notifySuccess } from "@/lib/notify";

interface UserRow {
  id?: string;
  username?: string;
  email?: string | null;
  role?: string;
  disabled?: boolean;
  must_change_password?: boolean;
  created_at?: string;
  last_login_at?: string | null;
  generated_password?: string | null;
}

const ROLE_OPTIONS = [
  { value: "admin", label: "Admin" },
  { value: "user", label: "User" },
  { value: "restricted", label: "Restricted" },
];

// ---- create user ---------------------------------------------------------

function CreateUserDialog({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const [username, setUsername] = useState("");
  const [email, setEmail] = useState("");
  const [role, setRole] = useState("user");
  const [generatePassword, setGeneratePassword] = useState(true);
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [createdPassword, setCreatedPassword] = useState<string | null>(null);

  const submit = async () => {
    setError(null);
    setBusy(true);
    try {
      const res = await apiPost<UserRow>("/admin/users", {
        username: username.trim(),
        ...(generatePassword ? { generate_password: true } : { password }),
        ...(email.trim() ? { email: email.trim() } : {}),
        role,
        disabled: false,
      });
      notifySuccess("User created");
      setCreatedPassword(res.generated_password ?? null);
      await queryClient.invalidateQueries({ queryKey: ["system", "users"] });
    } catch (err) {
      setError(readRefusal(err, "Could not create the user").message);
    } finally {
      setBusy(false);
    }
  };

  const close = () => {
    setCreatedPassword(null);
    setUsername("");
    setEmail("");
    setRole("user");
    setGeneratePassword(true);
    setPassword("");
    setError(null);
    onClose();
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => !next && close()}
      title="New user"
    >
      {createdPassword ? (
        <div className="flex flex-col gap-3">
          <p className="text-[13px] text-text">
            User created. Copy this temporary password now - it is shown once.
          </p>
          <code className="rounded-md border border-border-subtle bg-bg-1 p-2 text-[13px] text-text">
            {createdPassword}
          </code>
          <div className="flex justify-end">
            <Button variant="primary" onClick={close}>
              Done
            </Button>
          </div>
        </div>
      ) : (
        <div className="flex flex-col gap-4">
          <FormField label="Username" required>
            <Input
              value={username}
              onChange={(e) => setUsername(e.target.value)}
            />
          </FormField>
          <FormField label="Email">
            <Input
              type="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
            />
          </FormField>
          <FormField label="Role">
            <Select
              aria-label="Role"
              value={role}
              onValueChange={setRole}
              options={ROLE_OPTIONS}
            />
          </FormField>
          <div className="flex items-center justify-between gap-3">
            <p className="text-[13px] font-medium text-text">
              Generate temporary password
            </p>
            <Switch
              aria-label="Generate temporary password"
              checked={generatePassword}
              onCheckedChange={setGeneratePassword}
            />
          </div>
          {!generatePassword ? (
            <FormField label="Password" required>
              <Input
                type="password"
                autoComplete="new-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
            </FormField>
          ) : null}
          {error ? (
            <p role="alert" className="text-[13px] text-danger">
              {error}
            </p>
          ) : null}
          <div className="flex justify-end gap-2">
            <Button
              variant="ghost"
              onClick={close}
              aria-disabled={busy ? true : undefined}
            >
              Cancel
            </Button>
            <Button
              variant="primary"
              busy={busy}
              disabled={!username.trim() || (!generatePassword && !password)}
              onClick={submit}
            >
              Create user
            </Button>
          </div>
        </div>
      )}
    </Dialog>
  );
}

// ---- list ----------------------------------------------------------------

export function UsersPage() {
  const queryClient = useQueryClient();
  const [search, setSearch] = useState("");
  const [offset, setOffset] = useState(0);
  const limit = 50;
  const users = useQuery({
    queryKey: ["system", "users"],
    queryFn: ({ signal }) =>
      apiGet<{ items: UserRow[] }>("/admin/users", { signal }),
    refetchInterval: UNANNOUNCED_POLL_MS,
  });
  const [createOpen, setCreateOpen] = useState(false);
  const [resetTarget, setResetTarget] = useState<UserRow | null>(null);
  const [resetBusy, setResetBusy] = useState(false);
  const [resetResult, setResetResult] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<UserRow | null>(null);
  const [deleteBusy, setDeleteBusy] = useState(false);

  const filtered = useMemo(() => {
    const term = search.trim().toLowerCase();
    const items = users.data?.items ?? [];
    if (!term) return items;
    return items.filter(
      (u) =>
        (u.username ?? "").toLowerCase().includes(term) ||
        (u.email ?? "").toLowerCase().includes(term),
    );
  }, [users.data, search]);
  const items = filtered.slice(offset, offset + limit);

  const patchUser = async (id: string, body: Record<string, unknown>) => {
    try {
      await apiPatch(`/admin/users/${encodeURIComponent(id)}`, body);
      await queryClient.invalidateQueries({ queryKey: ["system", "users"] });
    } catch (err) {
      notifyError(err, "Could not update the user");
    }
  };

  const resetPassword = async () => {
    if (!resetTarget?.id) return;
    setResetBusy(true);
    try {
      const res = await apiPatch<UserRow>(
        `/admin/users/${encodeURIComponent(resetTarget.id)}`,
        { generate_password: true },
      );
      setResetResult(res.generated_password ?? null);
      await queryClient.invalidateQueries({ queryKey: ["system", "users"] });
    } catch (err) {
      notifyError(err, "Could not reset the password");
    } finally {
      setResetBusy(false);
    }
  };

  const deleteUser = async () => {
    if (!deleteTarget?.id) return;
    setDeleteBusy(true);
    try {
      await apiDelete(`/admin/users/${encodeURIComponent(deleteTarget.id)}`);
      notifySuccess("User deleted");
      setDeleteTarget(null);
      await queryClient.invalidateQueries({ queryKey: ["system", "users"] });
    } catch (err) {
      notifyError(err, "Could not delete the user");
    } finally {
      setDeleteBusy(false);
    }
  };

  return (
    <>
      <EntityListPage<UserRow>
        title="Users"
        noun="users"
        singular="user"
        total={filtered.length}
        items={items}
        getId={(row) => String(row.id ?? "")}
        loading={users.isLoading}
        error={users.error}
        onRetry={() => users.refetch()}
        onSearch={(q) => {
          setSearch(q);
          setOffset(0);
        }}
        searchPlaceholder="Search users..."
        onNew={() => setCreateOpen(true)}
        newLabel="New user"
        renderRow={(row) => (
          <div className="flex w-full flex-col gap-0.5">
            <span className="flex items-center gap-2">
              <span className="text-[14px] font-medium text-text">
                {row.username}
              </span>
              <Badge tone="neutral">{row.role}</Badge>
              {row.disabled ? <Badge tone="danger">disabled</Badge> : null}
              {row.must_change_password ? (
                <Badge tone="warn">must change password</Badge>
              ) : null}
            </span>
            <span className="text-[13px] text-text-muted">
              {row.email ?? "no email"}
            </span>
          </div>
        )}
        rowActions={(row) => (
          <div className="flex items-center gap-2">
            <Switch
              aria-label={`Enable ${row.username}`}
              checked={!row.disabled}
              onCheckedChange={(next) =>
                void patchUser(String(row.id ?? ""), { disabled: !next })
              }
            />
            <Select
              aria-label={`Role for ${row.username}`}
              value={row.role ?? "user"}
              onValueChange={(next) =>
                void patchUser(String(row.id ?? ""), { role: next })
              }
              options={ROLE_OPTIONS}
            />
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setResetTarget(row)}
            >
              Reset password
            </Button>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setDeleteTarget(row)}
            >
              Delete
            </Button>
          </div>
        )}
        offset={offset}
        limit={limit}
        onPageChange={setOffset}
        emptyHeading="No users yet"
        emptyGuidance="Users are the people who can sign in to this installation."
      />
      <CreateUserDialog
        open={createOpen}
        onClose={() => setCreateOpen(false)}
      />

      <Dialog
        open={resetTarget != null}
        onOpenChange={(next) => {
          if (!next) {
            setResetTarget(null);
            setResetResult(null);
          }
        }}
        title={resetResult ? "New password" : "Reset password"}
      >
        {resetResult ? (
          <div className="flex flex-col gap-3">
            <p className="text-[13px] text-text">
              Copy this temporary password now - it is shown once.
            </p>
            <code className="rounded-md border border-border-subtle bg-bg-1 p-2 text-[13px] text-text">
              {resetResult}
            </code>
            <div className="flex justify-end">
              <Button
                variant="primary"
                onClick={() => {
                  setResetTarget(null);
                  setResetResult(null);
                }}
              >
                Done
              </Button>
            </div>
          </div>
        ) : (
          <div className="flex flex-col gap-3">
            <p className="text-[13px] text-text-secondary">
              Generate a new temporary password for {resetTarget?.username}.
              They will be asked to change it at next sign-in.
            </p>
            <div className="flex justify-end gap-2">
              <Button variant="ghost" onClick={() => setResetTarget(null)}>
                Cancel
              </Button>
              <Button
                variant="primary"
                busy={resetBusy}
                onClick={resetPassword}
              >
                Generate password
              </Button>
            </div>
          </div>
        )}
      </Dialog>

      <ConfirmDialog
        open={deleteTarget != null}
        onOpenChange={(next) => {
          if (!next) setDeleteTarget(null);
        }}
        title={`Delete ${deleteTarget?.username ?? "user"}?`}
        description="This removes the user. This cannot be undone."
        confirmLabel="Delete"
        busy={deleteBusy}
        onConfirm={deleteUser}
      />
    </>
  );
}
