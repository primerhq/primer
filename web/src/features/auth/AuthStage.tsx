import { useId, useRef, type PointerEvent, type ReactNode } from "react";
import { Moon, Sun } from "lucide-react";
import { usePreferences } from "@/stores/preferences";

const TRACE_PATHS = [
  "M 48 264 L 192 120 L 336 264 L 192 408 Z",
  "M 64 636 L 208 492 L 352 636 L 208 780 Z",
  "M 1392 264 L 1248 120 L 1104 264 L 1248 408 Z",
  "M 1376 636 L 1232 492 L 1088 636 L 1232 780 Z",
  "M 384 180 L 576 72 L 864 72 L 1056 180",
  "M 384 720 L 576 828 L 864 828 L 1056 720",
] as const;

const TRACE_NODES = [
  { cx: 192, cy: 120 },
  { cx: 1248, cy: 120 },
  { cx: 208, cy: 780 },
  { cx: 1232, cy: 780 },
] as const;

export function AuthStage({
  children,
  maxWidth = "416px",
}: {
  children: ReactNode;
  maxWidth?: "416px" | "440px";
}) {
  const stageRef = useRef<HTMLElement>(null);
  const patternId = `primer-auth-lattice-${useId().replace(/:/g, "")}`;
  const themeChoice = usePreferences((state) => state.themeChoice);
  const setThemeChoice = usePreferences((state) => state.setThemeChoice);
  const documentTheme = document.documentElement.getAttribute("data-theme");
  const effectiveTheme =
    documentTheme === "light" || documentTheme === "dark"
      ? documentTheme
      : themeChoice === "system"
        ? window.matchMedia?.("(prefers-color-scheme: light)").matches
          ? "light"
          : "dark"
        : themeChoice;

  const handlePointerMove = (event: PointerEvent<HTMLElement>): void => {
    if (
      event.pointerType !== "mouse" ||
      window.matchMedia?.("(prefers-reduced-motion: reduce)").matches
    ) {
      return;
    }
    const stage = stageRef.current;
    if (!stage) return;
    const rect = stage.getBoundingClientRect();
    if (rect.width === 0 || rect.height === 0) return;
    const x = ((event.clientX - rect.left) / rect.width) * 100;
    const y = ((event.clientY - rect.top) / rect.height) * 100;
    stage.style.setProperty("--auth-mx", `${x.toFixed(1)}%`);
    stage.style.setProperty("--auth-my", `${y.toFixed(1)}%`);
  };

  return (
    <main
      ref={stageRef}
      onPointerMove={handlePointerMove}
      className="primer-auth-stage relative flex min-h-dvh flex-col items-center justify-center overflow-hidden bg-bg px-4 py-10 sm:p-6"
    >
      <div
        data-testid="auth-backdrop"
        aria-hidden="true"
        className="pointer-events-none absolute inset-0 overflow-hidden select-none"
      >
        <div className="primer-auth-orb primer-auth-orb-a" />
        <div className="primer-auth-orb primer-auth-orb-b" />
        <div className="primer-auth-spotlight" />
        <div className="primer-auth-dots" />
        <div className="primer-auth-lattice-mask">
          <svg className="h-full w-full" aria-hidden="true">
            <defs>
              <pattern
                id={patternId}
                width="64"
                height="64"
                patternUnits="userSpaceOnUse"
              >
                <path
                  d="M 32 0 L 64 32 L 32 64 L 0 32 Z"
                  fill="none"
                  stroke="var(--border-subtle)"
                  strokeWidth="0.9"
                />
                <path
                  d="M 32 16 L 48 32 L 32 48 L 16 32 Z"
                  fill="none"
                  stroke="var(--border-subtle)"
                  strokeWidth="0.65"
                  strokeOpacity="0.55"
                />
                <circle
                  cx="32"
                  cy="0"
                  r="1.1"
                  fill="var(--border-control)"
                  fillOpacity="0.45"
                />
                <circle
                  cx="0"
                  cy="32"
                  r="1.1"
                  fill="var(--border-control)"
                  fillOpacity="0.45"
                />
                <circle
                  cx="32"
                  cy="32"
                  r="1.25"
                  fill="var(--accent)"
                  fillOpacity="0.35"
                />
              </pattern>
            </defs>
            <rect width="100%" height="100%" fill={`url(#${patternId})`} />
          </svg>
        </div>
        <svg
          className="primer-auth-traces absolute inset-0 h-full w-full"
          aria-hidden="true"
          viewBox="0 0 1440 900"
          preserveAspectRatio="xMidYMid slice"
        >
          {TRACE_PATHS.map((path, index) => (
            <path
              key={path}
              d={path}
              stroke="var(--accent)"
              strokeWidth="1.25"
              strokeLinecap="round"
              fill="none"
              pathLength={100}
              className={`primer-auth-trace primer-auth-trace-${index + 1}`}
            />
          ))}
          {TRACE_NODES.map((node, index) => (
            <circle
              key={`${node.cx}-${node.cy}`}
              cx={node.cx}
              cy={node.cy}
              r="2.5"
              fill="var(--accent)"
              className={`primer-auth-node primer-auth-node-${index + 1}`}
            />
          ))}
        </svg>
      </div>

      <button
        type="button"
        data-testid="auth-theme-toggle"
        aria-label={`Switch to ${effectiveTheme === "dark" ? "light" : "dark"} theme`}
        onClick={() =>
          setThemeChoice(effectiveTheme === "dark" ? "light" : "dark")
        }
        className="absolute top-4 right-4 z-20 flex h-11 w-11 items-center justify-center rounded-lg border border-border-subtle bg-bg-elev/80 text-text-secondary backdrop-blur-md transition-colors hover:bg-bg-hover hover:text-text sm:h-9 sm:w-9"
      >
        {effectiveTheme === "dark" ? (
          <Sun size={16} aria-hidden="true" />
        ) : (
          <Moon size={16} aria-hidden="true" />
        )}
      </button>

      <div
        className="primer-auth-card relative z-10 overflow-hidden rounded-xl border border-border-subtle bg-bg-elev/92 p-7 shadow-[var(--shadow-elev)] backdrop-blur-md sm:p-8"
        style={{ width: `min(92vw, ${maxWidth})` }}
      >
        <div
          aria-hidden="true"
          className="primer-auth-card-sheen pointer-events-none absolute inset-x-0 top-0 h-px"
        />
        <div
          aria-hidden="true"
          className="primer-auth-card-glow pointer-events-none absolute inset-x-8 -top-12 h-24 rounded-full"
        />
        <div className="relative z-10">{children}</div>
      </div>

      <footer className="primer-auth-stagger-3 relative z-10 mt-6 flex items-center gap-2 font-mono text-[11px] tracking-[0.08em] text-text-muted uppercase">
        <span>Primer</span>
        <span
          aria-hidden="true"
          className="inline-block h-1.5 w-1.5 rotate-45 bg-accent/70"
        />
        <span>Operator Console</span>
      </footer>
    </main>
  );
}
