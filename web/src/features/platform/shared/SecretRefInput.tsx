import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Eye, EyeOff, KeyRound } from "lucide-react";
import { Badge, Button, Input, Popover } from "@/components/ui";
import { apiGet } from "@/api/client";

// A ${secret:NAME} reference: the value the platform injects at run time.
const SECRET_REF = /^\$\{secret:[^}]+\}$/;

export interface SecretRefInputProps {
  value: string;
  onChange: (val: string) => void;
  placeholder?: string;
  id?: string;
  "aria-label"?: string;
  disabled?: boolean;
}

// The control for API keys, tokens and secrets: masked by default with an
// eye toggle, a ${secret:NAME} reference shown cleanly in monospace with an
// accent "Secret" pill, and a picker that inserts a reference to an existing
// secret in one click (the list is fetched only when the picker opens).
export function SecretRefInput({
  value,
  onChange,
  placeholder,
  id,
  disabled,
  ...rest
}: SecretRefInputProps) {
  const [revealed, setRevealed] = useState(false);
  const [pickerOpen, setPickerOpen] = useState(false);
  const isSecretRef = SECRET_REF.test(value);

  const secretsQuery = useQuery({
    queryKey: ["platform", "/secrets", "options"],
    queryFn: ({ signal }) =>
      apiGet<{ items: Array<{ name?: string }> }>("/secrets?limit=200", {
        signal,
      }),
    enabled: pickerOpen,
  });

  const pick = (name: string) => {
    onChange(`\${secret:${name}}`);
    setPickerOpen(false);
  };

  return (
    <div className="flex items-center gap-1.5">
      <div className="relative min-w-0 flex-1">
        <Input
          id={id}
          aria-label={rest["aria-label"]}
          type={revealed && !isSecretRef ? "text" : "password"}
          autoComplete="off"
          disabled={disabled}
          placeholder={placeholder}
          value={value}
          onChange={(e) => onChange(e.target.value)}
          className={
            isSecretRef ? "pr-[76px] font-mono text-[13px]" : "pr-[76px]"
          }
        />
        <div className="absolute right-1 top-1/2 flex -translate-y-1/2 items-center">
          <Button
            variant="ghost"
            size="icon"
            aria-label={revealed ? "Hide value" : "Show value"}
            disabled={isSecretRef || disabled}
            onClick={() => setRevealed((v) => !v)}
          >
            {revealed ? (
              <EyeOff aria-hidden="true" size={15} />
            ) : (
              <Eye aria-hidden="true" size={15} />
            )}
          </Button>
          <Popover
            open={pickerOpen}
            onOpenChange={setPickerOpen}
            align="end"
            trigger={
              <Button
                variant="ghost"
                size="icon"
                aria-label="Insert a secret reference"
                disabled={disabled}
              >
                <KeyRound aria-hidden="true" size={15} />
              </Button>
            }
          >
            <div
              className="flex max-h-60 w-56 flex-col gap-0.5 overflow-y-auto"
              data-testid="secret-picker"
            >
              {secretsQuery.isPending ? (
                <p className="px-2 py-1 text-[13px] text-text-muted">
                  Loading secrets...
                </p>
              ) : (secretsQuery.data?.items ?? []).length === 0 ? (
                <p className="px-2 py-1 text-[13px] text-text-muted">
                  No secrets yet.
                </p>
              ) : (
                (secretsQuery.data?.items ?? []).map((secret) =>
                  secret.name != null ? (
                    <button
                      key={secret.name}
                      type="button"
                      className="rounded px-2 py-1.5 text-left font-mono text-[13px] text-text hover:bg-bg-hover"
                      onClick={() => pick(secret.name as string)}
                    >
                      {secret.name}
                    </button>
                  ) : null,
                )
              )}
            </div>
          </Popover>
        </div>
      </div>
      {isSecretRef ? (
        <Badge tone="accent" className="shrink-0">
          Secret
        </Badge>
      ) : null}
    </div>
  );
}
