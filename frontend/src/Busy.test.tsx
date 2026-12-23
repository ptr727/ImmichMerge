import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import Busy from "./Busy";

afterEach(cleanup);

describe("Busy", () => {
  it("shows a label with a Cancel button, announced as a status, and no progress bar", () => {
    const cancel = vi.fn();
    render(<Busy label="Finding candidates for Ann" onCancel={cancel} cancelTitle="Stop finding candidates" />);
    expect(screen.getByRole("status").textContent).toContain("Finding candidates for Ann");
    expect(screen.queryByRole("progressbar")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(cancel).toHaveBeenCalledTimes(1);
  });

  it("says what Cancel does as hover text, and that the cancel is taking effect once cancelling", () => {
    const { rerender } = render(<Busy label="Working" onCancel={() => undefined} cancelTitle="Stop the work" />);
    expect(screen.getByRole("button", { name: "Cancel" }).getAttribute("title")).toBe("Stop the work");
    rerender(<Busy label="Working" cancelling onCancel={() => undefined} cancelTitle="Stop the work" />);
    expect(screen.getByRole("button").getAttribute("title")).toBe("The cancel was requested and is taking effect");
  });

  it("carries both the turning spinner and the still icon, so reduced motion only has to pick one", () => {
    const { container } = render(<Busy label="Working" onCancel={() => undefined} cancelTitle="Stop the work" />);
    expect(container.querySelector(".busy-spinner")).not.toBeNull();
    expect(container.querySelector(".busy-still")).not.toBeNull();
  });

  it("shows no button for work that cannot be cancelled", () => {
    render(<Busy label="Saving" />);
    expect(screen.getByRole("status").textContent).toBe("Saving");
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("waits on Cancel once cancelling", () => {
    const cancel = vi.fn();
    render(<Busy label="Working" cancelling onCancel={cancel} cancelTitle="Stop the work" />);
    const button = screen.getByRole("button") as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    expect(screen.getByRole("status").textContent).toContain("Working, cancelling");
  });
});
