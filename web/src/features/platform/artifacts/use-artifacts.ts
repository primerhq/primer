import { useState } from "react";
import {
  useInfiniteQuery,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { apiGet } from "@/api/client";
import type { components } from "@/api/schema";
import type { AccessView, ArtifactInfo, ArtifactListing } from "@/api/types";
import { notifyError, notifySuccess } from "@/lib/notify";

export type VersionInfo = components["schemas"]["VersionInfo"];
export type UserRef = components["schemas"]["UserRef"];

/** The prefix of every query about artifacts: whatever changes one invalidates this. */
export const artifactsKey = ["artifacts"] as const;

export const artifactUrl = (id: string): string =>
  `/artifacts/${encodeURIComponent(id)}`;

/** The console's own page about an artifact. */
export const artifactHref = (id: string): string =>
  `/platform/artifacts/${encodeURIComponent(id)}`;

/** The artifacts a person may open, newest first, a page at a time. */
export function useArtifacts(workspaceId: string | null) {
  const query = useInfiniteQuery({
    queryKey: [...artifactsKey, "list", workspaceId],
    queryFn: ({ signal, pageParam }) => {
      const params = new URLSearchParams();
      if (workspaceId) params.set("workspace_id", workspaceId);
      if (pageParam) params.set("cursor", pageParam);
      const asked = params.toString();
      return apiGet<ArtifactListing>(`/artifacts${asked ? `?${asked}` : ""}`, {
        signal,
      });
    },
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
    // Agents make them, and nothing tells the page.
    refetchOnWindowFocus: true,
  });
  return {
    ...query,
    items: query.data?.pages.flatMap((page) => page.items) ?? [],
  };
}

export function useArtifact(id: string) {
  return useQuery({
    queryKey: [...artifactsKey, "one", id],
    queryFn: ({ signal }) => apiGet<ArtifactInfo>(artifactUrl(id), { signal }),
    refetchOnWindowFocus: true,
  });
}

/** The versions that are kept, newest first: only for who may change the artifact. */
export function useVersions(id: string, enabled: boolean) {
  return useQuery({
    queryKey: [...artifactsKey, "versions", id],
    queryFn: ({ signal }) =>
      apiGet<VersionInfo[]>(`${artifactUrl(id)}/versions`, { signal }),
    enabled,
    refetchOnWindowFocus: true,
  });
}

/** Who it is shared with: only for its owners. */
export function useSharing(id: string) {
  return useQuery({
    queryKey: [...artifactsKey, "sharing", id],
    queryFn: ({ signal }) =>
      apiGet<AccessView>(`${artifactUrl(id)}/access`, { signal }),
  });
}

/** People whose user name starts with what was typed. */
export function usePeople(typed: string) {
  const start = typed.trim();
  return useQuery({
    queryKey: ["users", "lookup", start],
    queryFn: ({ signal }) =>
      apiGet<UserRef[]>(`/users/lookup?q=${encodeURIComponent(start)}`, {
        signal,
      }),
    enabled: start !== "",
  });
}

/** The user names behind ids, by id, or null as long as they are not known. An id whose user is gone is not in it. */
export function useUserNames(ids: string[]): Record<string, string> | null {
  const wanted = [...new Set(ids)].sort();
  const found = useQuery({
    queryKey: ["users", "names", wanted],
    queryFn: ({ signal }) =>
      apiGet<UserRef[]>(
        `/users/lookup?ids=${encodeURIComponent(wanted.join(","))}`,
        { signal },
      ),
    enabled: wanted.length > 0,
  });
  if (found.data == null) return null;
  return Object.fromEntries(
    found.data.flatMap(({ id, username }) =>
      username ? [[id, username] as const] : [],
    ),
  );
}

/** Who may open an artifact, in words. */
export const WHO: Record<
  ArtifactInfo["visibility"],
  { label: string; help: string }
> = {
  restricted: {
    label: "Chosen people",
    help: "Its owners, the people below, and whoever may open its workspace.",
  },
  authenticated: {
    label: "Everybody signed in",
    help: "Anybody with an account on this primer.",
  },
  public: {
    label: "Anybody on the internet",
    help: "Without signing in. You are asked once more before it opens.",
  },
};

/** One change to an artifact at a time. Everything about artifacts is read again after it, also when it was refused: then somebody else
 * was first. It is busy until that is there, so the next change starts from what is stored now. */
export function useChange() {
  const queryClient = useQueryClient();
  const [busy, setBusy] = useState(false);
  const run = async (
    change: () => Promise<unknown>,
    done?: string,
  ): Promise<boolean> => {
    setBusy(true);
    try {
      await change();
      if (done) notifySuccess(done);
      return true;
    } catch (err) {
      notifyError(err, "That did not work");
      return false;
    } finally {
      await queryClient.invalidateQueries({ queryKey: artifactsKey });
      setBusy(false);
    }
  };
  return { busy, run };
}
