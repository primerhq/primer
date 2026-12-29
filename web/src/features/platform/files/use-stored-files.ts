import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { apiDelete, apiGet, apiPost } from "@/api/client";
import type { components } from "@/api/schema";

export type StoredFile = components["schemas"]["StoredFileInfo"];
type Listing = components["schemas"]["StoredFileListing"];
type Usage = components["schemas"]["StoredFilesUsage"];

/** A file, or a folder: folders are only the paths of what is in them. */
export interface StoredItem {
  path: string;
  kind: "file" | "folder";
}

export const storedFilesUrl = (workspaceId: string): string =>
  `/workspaces/${encodeURIComponent(workspaceId)}/stored_files`;

/** The prefix of every query about a workspace's stored files. */
export const storedFilesKey = (workspaceId: string) =>
  ["stored-files", workspaceId] as const;

/** The page of a folder; the workspace's top without one. */
export function filesHref(workspaceId: string, folder = ""): string {
  const parts = [workspaceId, ...folder.split("/")].filter(Boolean);
  return `/platform/files/${parts.map(encodeURIComponent).join("/")}`;
}

/** The way back from filesHref. The router's own params take "%2F" in a name for a slash. */
export function readFilesHref(pathname: string): {
  workspaceId: string;
  folder: string;
} {
  const [workspaceId = "", ...folder] = pathname
    .split("/")
    .slice(3)
    .filter(Boolean)
    .map(decoded);
  return { workspaceId, folder: folder.join("/") };
}

function decoded(part: string): string {
  try {
    return decodeURIComponent(part);
  } catch {
    return part; // an address typed by hand
  }
}

export const baseName = (path: string): string =>
  path.slice(path.lastIndexOf("/") + 1);

/** What is directly in a folder, a page at a time. */
export function useStoredFiles(workspaceId: string, folder: string) {
  const query = useInfiniteQuery({
    queryKey: [...storedFilesKey(workspaceId), "folder", folder],
    queryFn: ({ signal, pageParam }) =>
      apiGet<Listing>(
        `${storedFilesUrl(workspaceId)}?under=${encodeURIComponent(folder)}${
          pageParam ? `&cursor=${encodeURIComponent(pageParam)}` : ""
        }`,
        { signal },
      ),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
    // Agents add files too, and nothing tells the page.
    refetchOnWindowFocus: true,
  });
  const pages = query.data?.pages ?? [];
  return {
    ...query,
    folders: pages.flatMap((page) => page.folders ?? []),
    files: pages.flatMap((page) => page.files ?? []),
  };
}

/** How many files the workspace keeps, and their size. */
export function useStoredFilesUsage(workspaceId: string, enabled = true) {
  return useQuery({
    queryKey: [...storedFilesKey(workspaceId), "usage"],
    queryFn: ({ signal }) =>
      apiGet<Usage>(`${storedFilesUrl(workspaceId)}/usage`, { signal }),
    enabled,
  });
}

export function moveStored(
  workspaceId: string,
  src: string,
  dst: string,
): Promise<{ moved: number }> {
  return apiPost(`${storedFilesUrl(workspaceId)}/move`, { src, dst });
}

export function deleteStored(
  workspaceId: string,
  { path, kind }: StoredItem,
): Promise<{ deleted: number }> {
  return apiDelete(
    `${storedFilesUrl(workspaceId)}?path=${encodeURIComponent(path)}&recursive=${kind === "folder"}`,
  );
}
