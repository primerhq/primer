import { useSoon } from "@/artifact/PermissionPrompt";
import { Banner } from "@/components/ui/Banner";
import { Button } from "@/components/ui/Button";
import { Dialog } from "@/components/ui/Dialog";

/** A call that waits for a yes. */
export interface Approval {
  tool: string;
  /** What it is called with, as text: a number here cannot hold every number there. */
  arguments: string;
  /** Where it works, when it runs in a session. */
  workspace?: string;
  /** Why the policy asks, when it says so. */
  reason: string | null;
  /** Who else decides, when the viewer cannot. */
  others: { users?: string[]; roles?: string[] } | null;
  /** The last answer did not reach primer. */
  again?: boolean;
}

/** Text with what the eye would not see: a character that shows nothing or turns the text around it stands there as its number. */
const plain = (text: string) =>
  text.replace(
    /[\p{Cf}\p{Zl}\p{Zp}\p{Default_Ignorable_Code_Point}\u2800\u007f-\u009f]/gu,
    (sign) => `\\u{${sign.codePointAt(0)?.toString(16)}}`,
  );

/** From here on the arguments may not fit into their box. */
const LONG = 1000;

function whoElse({ users = [], roles = [] }: Approval["others"] & object) {
  const names = [
    ...users,
    ...roles
      .filter((role) => role !== "admin")
      .map((role) => `anybody with the role ${role}`),
  ];
  return names.length > 0 ? `${names.join(", ")} or an admin` : "an admin";
}

function Call({ approval }: { approval: Approval }) {
  const { length } = approval.arguments;
  return (
    <>
      <p className="break-all font-mono text-[13px]">{plain(approval.tool)}</p>
      {approval.workspace ? (
        <p className="break-words text-[13px]">
          In the workspace <bdi>{plain(approval.workspace)}</bdi>
        </p>
      ) : null}
      <section
        aria-label="Arguments"
        className="mt-2 max-h-[40vh] overflow-auto rounded-md border border-border-subtle bg-bg-2 p-2"
      >
        <pre className="whitespace-pre-wrap break-all text-[12px] text-text-secondary">
          {plain(approval.arguments)}
        </pre>
      </section>
      {length > LONG ? (
        <p className="mt-1 text-[12px] text-text-muted">
          These are {length.toLocaleString("en")} characters. Scroll to see them
          all.
        </p>
      ) : null}
      {approval.reason ? (
        <p className="mt-2 break-words text-[13px]">
          Why you are asked: <bdi>{plain(approval.reason)}</bdi>
        </p>
      ) : null}
    </>
  );
}

export function ApprovalPopup({
  title,
  approval,
  onAnswer,
  onStop,
}: {
  title: string;
  approval: Approval;
  onAnswer: (approved: boolean) => void;
  /** Given once the page may go on with one call after the other: the viewer needs a way out. */
  onStop?: () => void;
}) {
  const soon = useSoon();

  if (approval.others === null) {
    return (
      <Dialog
        open
        title="Allow this call?"
        description={
          <>
            <bdi className="block break-words font-semibold">{title}</bdi>
            This page, or something it runs, wants to use this tool as you.
          </>
        }
        onOpenChange={() => {
          // Closing rejects, so a click that was meant for the page must not do it.
          if (soon) onAnswer(false);
        }}
      >
        {approval.again ? (
          <Banner tone="warn" className="mb-3">
            primer did not get your answer. Say it again.
          </Banner>
        ) : null}
        <Call approval={approval} />
        <div className="mt-4 flex flex-wrap justify-end gap-2">
          {onStop ? (
            <Button variant="ghost" disabled={!soon} onClick={onStop}>
              Reject all and stop this page
            </Button>
          ) : null}
          <Button
            variant="ghost"
            disabled={!soon}
            onClick={() => onAnswer(false)}
          >
            Reject
          </Button>
          <Button
            variant="primary"
            disabled={!soon}
            onClick={() => onAnswer(true)}
          >
            Approve
          </Button>
        </div>
      </Dialog>
    );
  }

  return (
    <Dialog
      open
      title="This waits for somebody else"
      description={
        <>
          <bdi className="block break-words font-semibold">{title}</bdi>
          It goes on once {whoElse(approval.others)} approves it in primer.
        </>
      }
      onOpenChange={() => onAnswer(false)}
    >
      <Call approval={approval} />
      <div className="mt-4 flex flex-wrap justify-end gap-2">
        {onStop ? (
          <Button variant="ghost" disabled={!soon} onClick={onStop}>
            Stop this page
          </Button>
        ) : null}
        <Button variant="ghost" onClick={() => onAnswer(false)}>
          Hide
        </Button>
      </div>
    </Dialog>
  );
}
