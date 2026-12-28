import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import RotationScan from "./RotationScan";
import { ROTATION_IDLE } from "./testStubs";
import type { RotationScanState } from "./types";

function serve(initial: RotationScanState) {
  const calls: string[] = [];
  const server = { document: initial, calls, refusal: null as string | null };
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      const method = init?.method ?? "GET";
      calls.push(`${method} ${url}`);
      if (method === "POST" && server.refusal !== null) {
        const body = { detail: server.refusal };
        return Promise.resolve({ ok: false, status: 503, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });
      }
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(server.document) });
    }),
  );
  return server;
}

const button = (name: string) => screen.getByRole<HTMLButtonElement>("button", { name });

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("RotationScan", () => {
  it("starts a scan and shows its progress and what waits", async () => {
    const server = serve(ROTATION_IDLE);
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toBe("Idle"));
    expect(screen.queryByTestId("rotation-waiting")).toBeNull();
    server.document = { ...ROTATION_IDLE, run: "one", state: "running", phase: "library", done: 3, total: 9, added: 2, unscored: 1, waiting: 4 };
    fireEvent.click(button("Start rotation scan"));
    await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toBe("running, the library"));
    expect(screen.getByTestId("rotation-done").textContent).toBe("3 of 9");
    expect(screen.getByTestId("rotation-counts").textContent).toBe("2 added, 0 updated, 0 kept, 1 unscored");
    expect(screen.getByTestId("rotation-waiting").textContent).toBe("4 of 300 proposals waiting");
    expect(server.calls).toContain("POST /api/orientation/rotation");
    fireEvent.click(button("Stop rotation scan"));
    await waitFor(() => expect(server.calls).toContain("POST /api/orientation/rotation/stop"));
  });

  it("reads the suspects again for a scan that ended before Start answered", async () => {
    const server = serve(ROTATION_IDLE);
    const changed = vi.fn();
    render(<RotationScan onChanged={changed} />);
    await waitFor(() => expect(screen.getByTestId("rotation-state").textContent).toBe("Idle"));
    server.document = { ...ROTATION_IDLE, run: "one", state: "finished", done: 2, total: 2, added: 1 };
    fireEvent.click(button("Start rotation scan"));
    await waitFor(() => expect(changed).toHaveBeenCalledWith("ended"));
    expect(changed).toHaveBeenCalledTimes(1);
  });

  it("says why a paused scan ended", async () => {
    serve({ ...ROTATION_IDLE, run: "one", state: "finished", error: "300 of its proposals wait for an answer.", waiting: 300 });
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("rotation-note").textContent).toContain("wait for an answer"));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("says that the trial compares it with the CLIP scan", async () => {
    serve(ROTATION_IDLE);
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(button("Start rotation scan").disabled).toBe(false));
    expect(button("Start rotation scan").title).toContain("compared with the CLIP one");
    expect(screen.getByText("Rotation model").title).toContain("both opinions are stored");
  });

  it("says where the model file is missing and offers no start", async () => {
    const unavailable = "The rotation model is unavailable, since IMMICHMERGE_ROTATION_MODEL is not set";
    serve({ ...ROTATION_IDLE, unavailable });
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByTestId("rotation-unavailable").textContent).toBe(unavailable));
    expect(button("Start rotation scan").disabled).toBe(true);
    expect(button("Start rotation scan").title).toBe(unavailable);
  });

  it("shows the server's refusal of a start", async () => {
    const server = serve(ROTATION_IDLE);
    server.refusal = "The rotation model could not be loaded.";
    render(<RotationScan onChanged={vi.fn()} />);
    await waitFor(() => expect(button("Start rotation scan").disabled).toBe(false));
    fireEvent.click(button("Start rotation scan"));
    await waitFor(() => expect(screen.getByTestId("rotation-request-error").textContent).toContain("could not be loaded"));
  });
});
