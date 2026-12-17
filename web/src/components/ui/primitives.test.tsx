import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { BrandLogo } from "@/components/ui/BrandLogo";
import { Button } from "@/components/ui/Button";
import { Dialog } from "@/components/ui/Dialog";
import { FormField } from "@/components/ui/FormField";
import { Tab, TabPanel, Tabs, TabsList } from "@/components/ui/Tabs";
import { ToastHost, useToastStore } from "@/components/ui/Toast";

function TabsHarness() {
  const [value, setValue] = useState("one");
  return (
    <Tabs value={value} onValueChange={setValue}>
      <TabsList>
        <Tab value="one">One</Tab>
        <Tab value="two">Two</Tab>
      </TabsList>
      <TabPanel value="one">Panel one</TabPanel>
      <TabPanel value="two">Panel two</TabPanel>
    </Tabs>
  );
}

describe("Button", () => {
  test("busy blocks clicks, marks aria-disabled and aria-busy, stays focusable", async () => {
    const onClick = vi.fn();
    const user = userEvent.setup();
    render(
      <Button busy onClick={onClick}>
        Save
      </Button>,
    );
    const button = screen.getByRole("button", { name: /save/i });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAttribute("aria-busy", "true");

    await user.click(button);
    expect(onClick).not.toHaveBeenCalled();

    // Native disabled would drop focus to <body>; busy must not.
    button.focus();
    expect(document.activeElement).toBe(button);
  });

  test("blocked blocks clicks but shows no spinner", async () => {
    const onClick = vi.fn();
    const user = userEvent.setup();
    render(
      <Button blocked onClick={onClick}>
        Go
      </Button>,
    );
    const button = screen.getByRole("button", { name: /go/i });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).not.toHaveAttribute("aria-busy");
    await user.click(button);
    expect(onClick).not.toHaveBeenCalled();
    button.focus();
    expect(document.activeElement).toBe(button);
  });

  test("a normal button fires its click", async () => {
    const onClick = vi.fn();
    const user = userEvent.setup();
    render(<Button onClick={onClick}>Run</Button>);
    await user.click(screen.getByRole("button", { name: /run/i }));
    expect(onClick).toHaveBeenCalledTimes(1);
  });
});

describe("FormField", () => {
  test("links the control to help and error, marks aria-invalid", () => {
    render(
      <FormField label="Name" help="Shown in audit logs" error="Required">
        <input data-testid="control" />
      </FormField>,
    );
    const input = screen.getByTestId("control");
    const label = screen.getByText(/name/i);
    expect(label).toHaveAttribute("for", input.id);
    const describedBy = input.getAttribute("aria-describedby") ?? "";
    expect(describedBy).toContain(`${input.id}-help`);
    expect(describedBy).toContain(`${input.id}-error`);
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByRole("alert")).toHaveTextContent("Required");
  });

  test("no error means no aria-invalid", () => {
    render(
      <FormField label="Email">
        <input data-testid="control" />
      </FormField>,
    );
    expect(screen.getByTestId("control")).not.toHaveAttribute("aria-invalid");
  });
});

describe("Dialog", () => {
  test("Escape dismisses and reports through onOpenChange", async () => {
    const onOpenChange = vi.fn();
    const user = userEvent.setup();
    render(
      <Dialog open onOpenChange={onOpenChange} title="Confirm">
        <p>Body</p>
      </Dialog>,
    );
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  test("renders an explicit Close button", () => {
    render(
      <Dialog open onOpenChange={() => undefined} title="Confirm">
        <p>Body</p>
      </Dialog>,
    );
    expect(screen.getByRole("button", { name: /close/i })).toBeInTheDocument();
  });
});

describe("Tabs", () => {
  test("arrow keys move between tabs", async () => {
    const user = userEvent.setup();
    render(<TabsHarness />);
    const first = screen.getByRole("tab", { name: "One" });
    first.focus();
    await user.keyboard("{ArrowRight}");
    const second = screen.getByRole("tab", { name: "Two" });
    expect(second).toHaveAttribute("data-state", "active");
    expect(first).toHaveAttribute("data-state", "inactive");
  });
});

describe("ToastHost", () => {
  beforeEach(() => {
    useToastStore.setState({ toasts: [] });
  });

  test("pushes a toast with a copy-request-ID button and dismisses it", async () => {
    const user = userEvent.setup();
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    render(<ToastHost />);
    act(() => {
      useToastStore.getState().push({
        tone: "error",
        message: "Workspace delete failed",
        requestId: "req-42",
      });
    });
    expect(screen.getByText("Workspace delete failed")).toBeInTheDocument();
    const copy = screen.getByRole("button", { name: /copy request id/i });
    await user.click(copy);
    expect(writeText).toHaveBeenCalledWith("req-42");

    await user.click(screen.getByRole("button", { name: /dismiss/i }));
    expect(screen.queryByText("Workspace delete failed")).toBeNull();
  });
});

describe("BrandLogo", () => {
  test("is decorative by default: aria-hidden, no role or label", () => {
    const { container } = render(<BrandLogo />);
    const svg = container.querySelector("svg");
    expect(svg).not.toBeNull();
    expect(svg).toHaveAttribute("aria-hidden", "true");
    expect(svg).not.toHaveAttribute("role");
    expect(svg).not.toHaveAttribute("aria-label");
  });

  test("decorative={false} exposes role=img and the Primer label", () => {
    render(<BrandLogo decorative={false} />);
    expect(screen.getByRole("img", { name: "Primer" })).toBeInTheDocument();
  });

  test("renders the five diamond facets from theme tokens", () => {
    const { container } = render(<BrandLogo size={32} />);
    const svg = container.querySelector("svg");
    expect(svg).toHaveAttribute("width", "32");
    expect(svg).toHaveAttribute("height", "32");
    const polygons = svg?.querySelectorAll("polygon");
    expect(polygons).toHaveLength(5);
    // The bottom diamond carries the accent; the rest read --text.
    const fills = Array.from(polygons ?? []).map((p) => p.getAttribute("fill"));
    expect(fills).toContain("var(--accent)");
    expect(fills.filter((f) => f === "var(--text)")).toHaveLength(4);
  });
});
