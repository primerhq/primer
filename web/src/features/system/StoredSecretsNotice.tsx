import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { apiGet } from "@/api/client";
import { Banner, Button } from "@/components/ui";
import { useAuth } from "@/features/auth/useAuth";

// How the secrets in the database are kept, as GET /setup/protection says it.
export interface StoredSecrets {
  encrypted: boolean;
  source: "variable" | "file" | "made" | null;
  path: string | null;
  old_key_can_go: boolean;
}

interface Protection {
  stored_secrets?: StoredSecrets | null;
}

// As wide as the page below it.
const PLACE = "mx-auto mb-4 w-full max-w-[1380px]";

function copiedKey(path: string): string {
  return `primer.encryption-key-copied.${path}`;
}

function hasCopied(path: string): boolean {
  try {
    return window.localStorage.getItem(copiedKey(path)) === "1";
  } catch {
    return false;
  }
}

function markCopied(path: string): void {
  try {
    window.localStorage.setItem(copiedKey(path), "1");
  } catch {
    // Storage blocked: the banner hides for this render only.
  }
}

export function StoredSecretsNotice() {
  const { isAdmin } = useAuth();
  const [dismissed, setDismissed] = useState(false);

  const { data } = useQuery({
    queryKey: ["system", "protection"],
    queryFn: ({ signal }) =>
      apiGet<Protection>("/setup/protection", { signal }),
    enabled: isAdmin,
  });

  if (!isAdmin || !data?.stored_secrets || dismissed) return null;

  const { encrypted, source, path } = data.stored_secrets;

  if (!encrypted) {
    return (
      <Banner tone="warn" className={PLACE}>
        Stored secrets are not encrypted. Run <code>primer encryption on</code>{" "}
        on the server, then restart primer.
      </Banner>
    );
  }

  if (source === "made" && path != null) {
    if (hasCopied(path)) return null;
    return (
      <Banner tone="info" className={PLACE}>
        Primer made an encryption key at <code>{path}</code>. Keep a copy
        outside this machine. Without the key the stored secrets cannot be read.
        <Button
          size="sm"
          variant="secondary"
          className="mt-2"
          onClick={() => {
            markCopied(path);
            setDismissed(true);
          }}
        >
          I have a copy
        </Button>
      </Banner>
    );
  }

  return null;
}
