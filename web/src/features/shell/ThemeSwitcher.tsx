import { Button } from "@/components/ui";
import { usePreferences, type ThemeChoice } from "@/stores/preferences";

// The 3-way theme control (Light | Dark | System), shared by the account
// popover and the Profile section. A semantic fieldset: one group, one
// label, radio semantics come from the button group role.
const CHOICES: Array<{ value: ThemeChoice; label: string }> = [
  { value: "light", label: "Light" },
  { value: "dark", label: "Dark" },
  { value: "system", label: "System" },
];

export function ThemeSwitcher() {
  const choice = usePreferences((s) => s.themeChoice);
  const setThemeChoice = usePreferences((s) => s.setThemeChoice);

  return (
    <fieldset className="m-0 flex gap-1 border-0 p-0" aria-label="Theme">
      {CHOICES.map(({ value, label }) => (
        <Button
          key={value}
          size="sm"
          variant={choice === value ? "primary" : "secondary"}
          aria-pressed={choice === value}
          className="flex-1"
          onClick={() => setThemeChoice(value)}
        >
          {label}
        </Button>
      ))}
    </fieldset>
  );
}
