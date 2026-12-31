// The parts that stand in a line of text: a badge and a suggested reply.
import { type ReactNode, useContext } from "react";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import { messageBoxId, useDrafts } from "../../drafts";
import { AnswerBoxContext } from "./contexts";
import { readPart } from "./read";
import { ToneWord } from "./simple";
import { firstText, toneOf } from "./values";

// Puts the text in the message box and leaves the sending to the person: what
// an agent was talked into writing must not speak for them.
function ReplyButton({ sid, text }: { sid: string; text: string }) {
  const editMessage = useDrafts((s) => s.editMessage);
  const suggest = (): void => {
    editMessage(sid, (draft) => {
      const now = draft.text.trimEnd();
      if (now === "") return { ...draft, text };
      // Already the last line: a line that only ends the same way is another.
      if (now === text || now.endsWith(`\n${text}`)) return draft;
      return { ...draft, text: `${now}\n${text}` };
    });
    // To the words, to change them or send them.
    document.getElementById(messageBoxId(sid))?.focus();
  };
  return (
    <Button
      size="sm"
      // A suggestion may be a whole sentence: it wraps instead of running out.
      className="my-0.5 mr-1.5 h-auto min-h-8 whitespace-normal py-1 text-left"
      onClick={suggest}
    >
      {text}
    </Button>
  );
}

export function InlinePart({
  source,
  plain = false,
  children,
}: {
  source: string;
  /** Only the words: this stands in a link's label. */
  plain?: boolean;
  /** What stands between the tags, drawn. */
  children: ReactNode;
}): ReactNode {
  const box = useContext(AnswerBoxContext);
  const part = readPart(source, 0);
  if (box === null || part === null || part === "unfinished") return source;
  const text =
    part.inner.trim().replace(/\s+/g, " ") || firstText(part, "text", "label");
  if (text === "") return source;
  const words = part.inner.trim() === "" ? text : children;
  if (plain) return words;
  if (part.name === "Reply") {
    return box === "" ? words : <ReplyButton sid={box} text={text} />;
  }
  const tone = toneOf(part);
  return (
    <Badge tone={tone}>
      <ToneWord tone={tone} />
      {words}
    </Badge>
  );
}
