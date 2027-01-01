import { Globe } from "lucide-react";
import { Button } from "@/components/ui";
import { useBrowser, useBrowserParam } from "./use-browser";

// The way into the pop-up. It exists only while a browser runs: without one
// there is nothing to open, and the address stays clean.
export function OpenBrowserButton({
  sid,
  enabled,
  icon,
}: {
  sid: string;
  enabled: boolean;
  icon?: boolean;
}) {
  const info = useBrowser(sid, enabled);
  const { open } = useBrowserParam();
  if (!info?.running) return null;
  return (
    <Button
      variant={icon ? "ghost" : "secondary"}
      size={icon ? "icon" : "sm"}
      aria-label={icon ? "Open browser" : undefined}
      data-testid="open-browser"
      onClick={() => open(sid)}
    >
      {icon ? <Globe aria-hidden="true" size={16} /> : "Open browser"}
    </Button>
  );
}
