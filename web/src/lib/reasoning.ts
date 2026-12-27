// The reasoning choices of a model profile, for the profile form and the setup
// wizard. The server's null sends nothing, so the model's own default applies:
// that is not "off", and most models think unless told not to.
export const MODEL_DEFAULT = "default";
export const MODEL_DEFAULT_LABEL = "Model default";

export const REASONING_OPTIONS: Array<{ value: string; label: string }> = [
  { value: MODEL_DEFAULT, label: MODEL_DEFAULT_LABEL },
  ...["off", "minimal", "low", "medium", "high", "xhigh", "max"].map(
    (level) => ({ value: level, label: level }),
  ),
];

/** The value a profile stores for a picked choice. */
export function storedReasoning(choice: string): string | null {
  return choice === MODEL_DEFAULT ? null : choice;
}
