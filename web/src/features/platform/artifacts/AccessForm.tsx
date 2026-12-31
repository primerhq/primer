import { useState } from "react";
import { X } from "lucide-react";
import { apiPut, readRefusal } from "@/api/client";
import type { components } from "@/api/schema";
import type { AccessView, ArtifactInfo } from "@/api/types";
import {
  Banner,
  Button,
  FormField,
  Input,
  Select,
  Skeleton,
} from "@/components/ui";
import { useAuth } from "@/features/auth/useAuth";
import { ConfirmDialog } from "../shared";
import {
  type UserRef,
  WHO,
  artifactUrl,
  useChange,
  usePeople,
  useSharing,
} from "./use-artifacts";

type AccessUpdate = components["schemas"]["AccessUpdate"];
type Level = "read" | "full" | "owner";

const LEVELS = [
  { value: "read", label: "Can open it" },
  { value: "full", label: "Can change it" },
  { value: "owner", label: "Owner" },
];

/** Who may open an artifact, and who may change it. Every choice is saved at once. Only its owners see this. */
export function AccessForm({ page }: { page: ArtifactInfo }) {
  const { busy, run } = useChange();
  const chosen = page.asks_public ? "public" : page.visibility;
  return (
    <div className="flex flex-col gap-4">
      <fieldset disabled={busy} className="flex flex-col gap-2">
        <legend className="mb-2 text-[13px] font-medium text-text">
          Who may open it
        </legend>
        {(["restricted", "authenticated", "public"] as const).map((key) => (
          <label
            key={key}
            className="flex items-start gap-2 text-[13px] text-text"
          >
            <input
              type="radio"
              name="visibility"
              className="mt-0.5 accent-accent"
              checked={chosen === key}
              onChange={() =>
                void run(
                  () =>
                    apiPut(`${artifactUrl(page.id)}/visibility`, {
                      visibility: key,
                    }),
                  // Public is only asked for: the card comes up instead.
                  key === "public" ? undefined : "Saved",
                )
              }
            />
            <span className="min-w-0">
              {WHO[key].label}
              <span className="block text-text-muted">{WHO[key].help}</span>
            </span>
          </label>
        ))}
      </fieldset>
      {page.asks_public ? (
        <p className="text-[13px] text-text-muted">
          Waiting for your yes above. Until then it is open to:{" "}
          {WHO[page.visibility].label.toLowerCase()}.
        </p>
      ) : null}
      <People page={page} />
    </div>
  );
}

type Sharing = Pick<AccessUpdate, "owners"> & {
  grants: Record<string, "read" | "full">;
};

/** The sharing with one person on another level, or with none. */
function changed(view: AccessView, id: string, level: Level | null): Sharing {
  const owners = view.owners
    .map((owner) => owner.id)
    .filter((owner) => owner !== id);
  const grants = Object.fromEntries(
    view.grants
      .filter(({ user }) => user.id !== id)
      .map(({ user, level: held }) => [user.id, held]),
  );
  if (level === "owner") return { owners: [...owners, id], grants };
  return { owners, grants: level ? { ...grants, [id]: level } : grants };
}

/** How many people the lookup answers with at most. */
const LOOKUP_LIMIT = 10;

function People({ page }: { page: ArtifactInfo }) {
  const sharing = useSharing(page.id);
  const { busy, run } = useChange();
  const { username, isAdmin } = useAuth();
  const [typed, setTyped] = useState("");
  const [givingAway, setGivingAway] = useState<Sharing | null>(null);
  const found = usePeople(typed);

  if (sharing.isPending) return <Skeleton className="h-24 w-full" />;
  if (sharing.data == null) {
    return (
      <Banner
        tone="danger"
        title="Couldn't load who it is shared with"
        onRetry={() => void sharing.refetch()}
      >
        {readRefusal(sharing.error).message}
      </Banner>
    );
  }

  const view = sharing.data;
  const people: { user: UserRef; level: Level }[] = [
    ...view.owners.map((user) => ({ user, level: "owner" as const })),
    ...view.grants,
  ];
  const others = (found.data ?? []).filter(
    ({ id }) => !people.some(({ user }) => user.id === id),
  );
  const save = (next: Sharing) =>
    run(
      () =>
        apiPut(`${artifactUrl(page.id)}/access`, {
          ...next,
          public: view.public,
          public_tools: view.public_tools,
          rev: view.rev,
        }),
      "Saved",
    );
  const put = (user: UserRef, level: Level | null) => {
    const next = changed(view, user.id, level);
    const mine =
      user.username === username &&
      view.owners.some((owner) => owner.id === user.id);
    if (mine && level !== "owner") setGivingAway(next);
    else void save(next);
  };

  return (
    <div className="flex flex-col gap-3">
      <h3 className="text-[13px] font-medium text-text">People</h3>
      <ul aria-label="People" className="flex flex-col gap-2">
        {people.map(({ user, level }) => (
          <PersonRow
            key={user.id}
            user={user}
            level={level}
            // An artifact always has an owner.
            fixed={level === "owner" && view.owners.length === 1}
            busy={busy}
            onPick={(next) => put(user, next)}
          />
        ))}
      </ul>
      <FormField label="Share with">
        <Input
          placeholder="User name"
          maxLength={64}
          autoComplete="off"
          value={typed}
          onChange={(event) => setTyped(event.target.value)}
        />
      </FormField>
      {others.length > 0 ? (
        <ul aria-label="People found" className="flex flex-wrap gap-2">
          {others.map((user) => (
            <li key={user.id}>
              <Button
                size="sm"
                blocked={busy}
                onClick={() => {
                  // One made while sign-in was off has no owner yet.
                  put(user, view.owners.length === 0 ? "owner" : "read");
                  setTyped("");
                }}
              >
                {user.username}
              </Button>
            </li>
          ))}
        </ul>
      ) : null}
      {found.isSuccess && others.length === 0 ? (
        <p className="text-[13px] text-text-muted">
          {found.data.length < LOOKUP_LIMIT
            ? "Nobody else with that name."
            : "Type more of the name."}
        </p>
      ) : null}
      {found.isError ? (
        <p role="alert" className="text-[13px] text-danger">
          {readRefusal(found.error).message}
        </p>
      ) : null}
      <ConfirmDialog
        open={givingAway != null}
        onOpenChange={(open) => {
          if (!open) setGivingAway(null);
        }}
        title="Give this artifact away?"
        description={
          isAdmin
            ? "You stay able to change it only because you are an administrator."
            : "You will not be able to share or delete it any more."
        }
        confirmLabel="Give it away"
        busy={busy}
        onConfirm={() => {
          if (givingAway) void save(givingAway).then(() => setGivingAway(null));
        }}
      />
    </div>
  );
}

function PersonRow({
  user,
  level,
  fixed,
  busy,
  onPick,
}: {
  user: UserRef;
  level: Level;
  fixed: boolean;
  busy: boolean;
  onPick: (level: Level | null) => void;
}) {
  const name = user.username ?? "A deleted account";
  return (
    <li className="flex flex-wrap items-center gap-2">
      <span className="min-w-0 flex-1 break-words text-[13px] text-text">
        {name}
      </span>
      <Select
        aria-label={`What ${name} may do`}
        className="w-40"
        value={level}
        options={LEVELS}
        disabled={fixed || busy}
        onValueChange={(value) => onPick(value as Level)}
      />
      {fixed ? null : (
        <Button
          variant="ghost"
          size="icon"
          blocked={busy}
          aria-label={`Remove ${name}`}
          onClick={() => onPick(null)}
        >
          <X aria-hidden="true" size={16} />
        </Button>
      )}
    </li>
  );
}
