import { useNavigate } from "react-router-dom";
import { ChevronDown } from "lucide-react";
import { Button, DropdownMenu, DropdownMenuItem } from "@/components/ui";
import { usePreferences } from "@/stores/preferences";
import { useWorkspaces } from "@/features/studio/use-workspaces";

// The compact workspace switcher. Lazy-loaded: its radix menu machinery
// rides this chunk, not the first paint.
export function WorkspaceSwitcher() {
  const navigate = useNavigate();
  const { data: workspaces } = useWorkspaces();
  const activeWorkspaceId = usePreferences((s) => s.activeWorkspaceId);
  const prefs = usePreferences.getState();

  const activeName =
    workspaces?.items.find((w) => w.id === activeWorkspaceId)?.name ??
    workspaces?.items.find((w) => w.id === activeWorkspaceId)?.id ??
    "Workspace";

  return (
    <DropdownMenu
      trigger={
        <Button
          variant="ghost"
          size="sm"
          aria-haspopup="menu"
          className="max-w-[220px] max-sm:max-w-[96px]"
        >
          <span className="truncate">{activeName}</span>
          <ChevronDown aria-hidden="true" size={13} />
        </Button>
      }
    >
      {(workspaces?.items ?? []).map((w) => (
        <DropdownMenuItem
          key={w.id ?? ""}
          onSelect={() => {
            prefs.setActiveWorkspace(w.id ?? null);
            navigate(`/studio/w/${encodeURIComponent(w.id ?? "")}`);
          }}
        >
          {w.name ?? w.id}
        </DropdownMenuItem>
      ))}
    </DropdownMenu>
  );
}
