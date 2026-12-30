import type { Need } from "@/artifact/calls";

/** What the page wrote, set apart from our own words: an id cannot end the sentence and go on in our name. */
const Name = ({ children }: { children: string }) => (
  <bdi className="font-mono text-[12px]">{children}</bdi>
);

/** One thing a page may do, in words. */
export function NeedWords({ need }: { need: Need }) {
  switch (need.kind) {
    case "agent":
      return (
        <>
          Run the agent <Name>{need.id}</Name>
        </>
      );
    case "graph":
      return (
        <>
          Run the graph <Name>{need.id}</Name>
        </>
      );
    case "tool":
      return (
        <>
          Use the tool <Name>{need.id}</Name>
        </>
      );
    case "collection":
      return (
        <>
          {need.change ? "Read and change" : "Read"} the collection{" "}
          <Name>{need.id}</Name>
        </>
      );
    case "api":
      return need.method === "GET" ? (
        <>
          Read <Name>{need.path}</Name>
        </>
      ) : (
        <>
          Call <Name>{`${need.method} ${need.path}`}</Name>
        </>
      );
    case "everything":
      return <>Do anything you can do in primer</>;
  }
}

export const onlyReads = (need: Need) =>
  (need.kind === "api" && need.method === "GET") ||
  (need.kind === "collection" && !need.change);

/** 0 for everything, 1 for what changes or starts something, 2 for what only reads. */
function rank(need: Need) {
  if (need.kind === "everything") return 0;
  return onlyReads(need) ? 2 : 1;
}

/** What a page may do, the most first: that is not found at the end of a long list. */
export function NeedList({ needs }: { needs: Need[] }) {
  return (
    <ul className="max-h-[40vh] list-disc overflow-y-auto break-words pl-5 text-[13px]">
      {[...needs]
        .sort((a, b) => rank(a) - rank(b))
        .map((need) => (
          <li key={JSON.stringify(need)}>
            <NeedWords need={need} />
          </li>
        ))}
    </ul>
  );
}
