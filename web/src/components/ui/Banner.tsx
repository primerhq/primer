import { AlertTriangle, Check, Copy } from "lucide-react";
import { type ReactNode, useState } from "react";
import { Button } from "@/components/ui/Button";
import { cn } from "@/lib/cn";

export type BannerTone = "info" | "warn" | "danger" | "success";

const TONES: Record<BannerTone, string> = {
  info: "border-info/40 bg-info-dim text-info",
  warn: "border-warn/40 bg-warn-dim text-warn",
  danger: "border-danger/40 bg-danger-dim text-danger",
  success: "border-success/40 bg-success-dim text-success",
};

const ICONS: Record<BannerTone, typeof Check> = {
  info: AlertTriangle,
  warn: AlertTriangle,
  danger: AlertTriangle,
  success: Check,
};

export interface BannerProps {
  tone?: BannerTone;
  title?: string;
  children?: ReactNode;
  /** Called when the retry button is clicked. */
  onRetry?: () => void;
  /** What that button says, when retrying is not what it does. */
  retryLabel?: string;
  /** When present, a one-click copy-request-ID button appears. */
  requestId?: string | null;
  className?: string;
}

export function Banner({
  tone = "info",
  title,
  children,
  onRetry,
  retryLabel = "Retry",
  requestId,
  className,
}: BannerProps) {
  const [copied, setCopied] = useState(false);
  const Icon = ICONS[tone];
  return (
    <div
      role={tone === "danger" ? "alert" : "status"}
      className={cn(
        "flex items-start gap-3 rounded-md border p-3 text-[13px]",
        TONES[tone],
        className,
      )}
    >
      <Icon aria-hidden="true" size={16} className="mt-0.5 shrink-0" />
      <div className="min-w-0 flex-1">
        {title ? <p className="font-medium">{title}</p> : null}
        {children}
      </div>
      <div className="flex shrink-0 items-center gap-2">
        {onRetry ? (
          <Button size="sm" variant="ghost" onClick={onRetry}>
            {retryLabel}
          </Button>
        ) : null}
        {requestId ? (
          <Button
            size="sm"
            variant="ghost"
            onClick={() => {
              void navigator.clipboard
                .writeText(requestId)
                .then(() => setCopied(true));
            }}
          >
            <Copy aria-hidden="true" size={13} />
            {copied ? "Copied" : "Copy request ID"}
          </Button>
        ) : null}
      </div>
    </div>
  );
}
