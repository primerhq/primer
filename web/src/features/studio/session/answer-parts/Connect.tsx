// The sign-in to an MCP toolset in an answer. An agent writes the tag; only the
// person's press starts anything.
import { readRefusal } from "@/api/client";
import { useToolsetSignIn } from "@/api/use-toolset-sign-in";
import { SignInPage } from "@/components/SignInPage";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import { firstText, type PartProps } from "./values";

function SignIn({ toolset }: { toolset: string }) {
  const { status, error, busy, page, connect } = useToolsetSignIn(toolset);
  const state = status.data?.state;
  const problem =
    error ?? (status.error == null ? null : readRefusal(status.error).message);
  const ask = state !== undefined && state !== "not_applicable";
  return (
    <section
      aria-label={`Sign in to ${toolset}`}
      className="my-3 flex flex-wrap items-center gap-x-3 gap-y-2 rounded-md border border-border-subtle bg-bg-1 p-3 text-[14px]"
    >
      <span className="min-w-0 break-words font-medium text-text">
        {toolset}
      </span>
      {state === "connected" ? <Badge tone="success">Connected</Badge> : null}
      {state === "not_applicable" ? (
        <span className="text-text-secondary">needs no sign-in</span>
      ) : null}
      {ask && state !== "connected" ? (
        <Button
          variant="primary"
          size="sm"
          className="ml-auto"
          busy={busy}
          onClick={() => void connect()}
        >
          Connect
        </Button>
      ) : null}
      <SignInPage page={page} />
      {problem === null ? null : (
        <p role="alert" className="basis-full text-[13px] text-danger">
          {problem}
        </p>
      )}
    </section>
  );
}

export function Connect({ part, written }: PartProps) {
  const toolset = firstText(part, "toolset", "id").trim();
  return toolset === "" ? written : <SignIn key={toolset} toolset={toolset} />;
}
