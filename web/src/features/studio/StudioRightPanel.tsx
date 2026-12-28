import { Tabs, TabsList, Tab, TabPanel } from "@/components/ui";
import { cn } from "@/lib/cn";
import { useResizeStore } from "@/lib/ui-stores";
import { usePreferences, type RightPanelTab } from "@/stores/preferences";
import { FilesPanel } from "./FilesPanel";
import { AuditPanel } from "./AuditPanel";
import { SubscriptionsPanel } from "./SubscriptionsPanel";
import { useActiveSessionId, useSubscriptions } from "./subscriptions";

// The right panel: Files, Audit and Subscriptions tabs, bound to the persisted
// tab choice. Accessible Radix Tabs; arrow keys and Home/End are Radix's.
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
  const sid = useActiveSessionId(workspaceId);
  const count = useSubscriptions(sid).items.length;

  return (
    <aside
      aria-label="Files, subscriptions and audit panel"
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
      {/* min-h-0 flex-1: the tabs box stays as tall as the panel, so a long
          list scrolls inside it instead of being cut off. */}
      <Tabs
        value={tab}
        onValueChange={(v) => setTab(v as RightPanelTab)}
        className="min-h-0 flex-1"
      >
        <TabsList className="flex-wrap">
          <Tab value="files">Files</Tab>
          <Tab value="audit">Audit</Tab>
          <Tab value="subscriptions">
            {count > 0 ? `Subscriptions ${count}` : "Subscriptions"}
          </Tab>
        </TabsList>
        {/* Keyed by tab, so each tab opens at its top. */}
        <div key={tab} className="min-h-0 flex-1 overflow-y-auto">
          <TabPanel value="files">
            <FilesPanel workspaceId={workspaceId} />
          </TabPanel>
          <TabPanel value="audit">
            <AuditPanel workspaceId={workspaceId} />
          </TabPanel>
          <TabPanel value="subscriptions">
            <SubscriptionsPanel sid={sid} />
          </TabPanel>
        </div>
      </Tabs>
    </aside>
  );
}
