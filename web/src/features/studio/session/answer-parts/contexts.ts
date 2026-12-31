import { createContext } from "react";

/**
 * The session whose message box stands under the answers. Null where there is
 * none, such as a document or a file: the parts of an answer are then text. ""
 * is an answer whose session the box does not send to: a reply is then its words.
 */
export const AnswerBoxContext = createContext<string | null>(null);

/** Whether the answer is still being written: an open tag may yet be closed. */
export const LiveAnswerContext = createContext(false);
