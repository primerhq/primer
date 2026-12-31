import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@/api/schema";
import { apiDelete, apiGet, readRefusal } from "@/api/client";
import { Banner, Button, Skeleton } from "@/components/ui";
import { NeedList } from "@/artifact/NeedList";
import { formatFullDate, formatRelativeDate } from "@/lib/format-date";
import { notifyError, notifySuccess } from "@/lib/notify";

export type AllowedPage = components["schemas"]["AllowedPage"];

/** The artifacts a person let use primer as them, and the way to take that back. */
export function AllowedPages() {
  const queryClient = useQueryClient();
  const [takingBack, setTakingBack] = useState(false);

  const pages = useQuery({
    queryKey: ["artifact-permissions"],
    queryFn: ({ signal }) =>
      apiGet<AllowedPage[]>("/artifact_permissions", { signal }),
  });

  // One click takes a page back: giving it again is one click in the page.
  const takeBack = async (page: AllowedPage) => {
    setTakingBack(true);
    try {
      await apiDelete(
        `/artifact_permissions/${encodeURIComponent(page.artifact_id)}`,
      );
      notifySuccess("Taken back");
    } catch (error) {
      notifyError(error, "Could not take that back");
    } finally {
      setTakingBack(false);
      await queryClient.invalidateQueries({
        queryKey: ["artifact-permissions"],
      });
    }
  };

  return (
    <section className="rounded-lg border border-border-subtle bg-bg-elev p-4">
      <h2 className="text-[15px] font-semibold text-text">Pages you allowed</h2>
      <p className="text-[13px] text-text-muted">
        Artifacts that may use primer as you. When you take that back, what a
        page has started by then keeps running.
      </p>
      {pages.isLoading ? (
        <Skeleton className="mt-3 h-16 w-full" />
      ) : pages.error ? (
        <Banner
          tone="danger"
          className="mt-3"
          title="Couldn't load the pages you allowed"
          onRetry={() => pages.refetch()}
        >
          {readRefusal(pages.error).message}
        </Banner>
      ) : (pages.data?.length ?? 0) === 0 ? (
        <p className="mt-3 text-[13px] text-text-muted">
          You have not allowed any page to use primer.
        </p>
      ) : (
        <ul aria-label="Pages you allowed" className="mt-3 flex flex-col gap-2">
          {pages.data?.map((page) => {
            const name = page.title ?? "A page you can no longer open";
            return (
              <li
                key={page.artifact_id}
                className="rounded-md border border-border-subtle bg-bg-1 px-3 py-2"
              >
                <div className="flex flex-wrap items-center gap-3">
                  <bdi className="min-w-0 flex-1 break-words text-[14px] text-text">
                    {page.url ? (
                      <a
                        href={page.url}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        {name}
                      </a>
                    ) : (
                      name
                    )}
                  </bdi>
                  <time
                    className="text-[13px] text-text-muted"
                    title={formatFullDate(page.given_at)}
                  >
                    {formatRelativeDate(page.given_at)}
                  </time>
                  <Button
                    variant="ghost"
                    size="sm"
                    blocked={takingBack}
                    aria-label={`Take back what ${page.title ?? "this page"} may do`}
                    onClick={() => void takeBack(page)}
                  >
                    Take back
                  </Button>
                </div>
                <details>
                  <summary className="cursor-pointer text-[13px] text-text-secondary">
                    What it may do
                  </summary>
                  <NeedList needs={page.items} />
                </details>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
