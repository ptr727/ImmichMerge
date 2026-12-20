import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import StorePanel from "./StorePanel";
import type { StoreStatus } from "./types";

afterEach(cleanup);

const failed: StoreStatus = {
  state: "error",
  error: "RuntimeError: database is gone",
  faces: 0,
  people: 0,
  named_people: 0,
  loose_faces: 0,
  dimension: 0,
  assignment_generation: 0,
  expected_faces: null,
};

describe("StorePanel in the error state", () => {
  it("offers a retry and shows why a retry itself failed", () => {
    const retry = vi.fn();
    render(<StorePanel store={failed} fetchError="Refresh failed with HTTP 503" onRetry={retry} />);
    expect(screen.getByText("RuntimeError: database is gone")).toBeTruthy();
    expect(screen.getByTestId("refresh-error").textContent).toContain("HTTP 503");
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(retry).toHaveBeenCalledTimes(1);
  });
});

const loading: StoreStatus = { ...failed, state: "loading", error: null };
const cancelled: StoreStatus = { ...failed, state: "cancelled", error: null };

describe("StorePanel while loading", () => {
  it("shows a spinner with a Cancel that cancels the load, and no progress bar", () => {
    const cancel = vi.fn();
    render(<StorePanel store={loading} fetchError={null} onRetry={vi.fn()} onCancelLoad={cancel} />);
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(screen.getByTestId("busy")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(cancel).toHaveBeenCalledTimes(1);
  });

  it("names the count the load reads, and every face until the load has counted them", () => {
    const { rerender } = render(<StorePanel store={loading} fetchError={null} onRetry={vi.fn()} />);
    expect(screen.getByTestId("store-panel").textContent).toContain("Reading every face into memory.");
    rerender(<StorePanel store={{ ...loading, expected_faces: 12345 }} fetchError={null} onRetry={vi.fn()} />);
    expect(screen.getByTestId("store-panel").textContent).toContain("Reading about 12,345 faces into memory.");
  });

  it("disables Cancel once it was asked for", () => {
    render(<StorePanel store={loading} fetchError={null} cancelling onRetry={vi.fn()} />);
    expect((screen.getByRole("button", { name: "Cancelling..." }) as HTMLButtonElement).disabled).toBe(true);
  });
});

describe("StorePanel after a cancel", () => {
  it("says loading was cancelled and offers Load, which restarts it", () => {
    const load = vi.fn();
    render(<StorePanel store={cancelled} fetchError={null} onRetry={load} />);
    expect(screen.getByText("Loading was cancelled")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Load" }));
    expect(load).toHaveBeenCalledTimes(1);
  });

  it("shows a refresh in flight as a spinner whose Cancel stops waiting", () => {
    const stop = vi.fn();
    render(<StorePanel store={cancelled} fetchError={null} refreshing onRetry={vi.fn()} onCancelRefresh={stop} />);
    expect(screen.queryByText("Loading was cancelled")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(stop).toHaveBeenCalledTimes(1);
  });
});

describe("StorePanel hover text", () => {
  it("says what Retry, Load, and Cancel do in each state", () => {
    const { rerender } = render(<StorePanel store={null} fetchError="offline" onRetry={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Retry" }).getAttribute("title")).toBe("Ask the server for the face store's state again");
    rerender(<StorePanel store={failed} fetchError={null} onRetry={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Retry" }).getAttribute("title")).toBe("Start the load again, which reads every face from the source");
    rerender(<StorePanel store={cancelled} fetchError={null} onRetry={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Load" }).getAttribute("title")).toBe("Start the load, which reads every face from the source");
    rerender(<StorePanel store={loading} fetchError={null} onRetry={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Cancel" }).getAttribute("title")).toBe("Cancel the load. No faces are loaded, and the load can be started again.");
  });
});
