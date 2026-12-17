import { Tabs, TabsList, Tab, TabPanel } from "@/components/ui";
import { cn } from "@/lib/cn";
import { useResizeStore } from "@/lib/ui-stores";
import { usePreferences, type RightPanelTab } from "@/stores/preferences";
import { FilesPanel } from "./FilesPanel";
import { AuditPanel } from "./AuditPanel";

// The right panel: Files and Audit tabs, bound to the persisted tab
// choice. Accessible Radix Tabs; arrow keys and Home/End are Radix's.
// `embedded` drops the fixed width and border for use inside a mobile
// Sheet.
export function StudioRightPanel({
  workspaceId,
  embedded = false,
}: {
  workspaceId: string;
  embedded?: boolean;
}) {
  const tab = usePreferences((s) => s.rightPanelTab);
  const setTab = usePreferences((s) => s.setRightPanelTab);
  const resizing = useResizeStore((s) => s.resizing);
  const panelWidth = usePreferences((s) => s.rightPanelWidth);

  return (
    <aside
      aria-label="Files and audit panel"
      className={cn(
        "flex flex-col overflow-hidden",
        embedded
          ? "w-full"
          : cn(
              "shrink-0 border-l border-border-subtle bg-bg-1",
              !resizing && "transition-[width] duration-150 ease-out",
            ),
      )}
      style={embedded ? undefined : { width: panelWidth }}
    >
      <Tabs value={tab} onValueChange={(v) => setTab(v as RightPanelTab)}>
        <TabsList>
          <Tab value="files">Files</Tab>
          <Tab value="audit">Audit</Tab>
        </TabsList>
        <div className="min-h-0 flex-1 overflow-y-auto">
          <TabPanel value="files">
            <FilesPanel workspaceId={workspaceId} />
          </TabPanel>
          <TabPanel value="audit">
            <AuditPanel workspaceId={workspaceId} />
          </TabPanel>
        </div>
      </Tabs>
    </aside>
  );
}
