import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import UpdateNotice from "./UpdateNotice";
import { FROM_APP } from "./testStubs";
import { POLL_MS, usePolled } from "./usePolled";

const SENTENCE = "ImmichMerge was updated. Reload this page to use the new version.";

function builtAs(version: string | null) {
  document.head.innerHTML = version === null ? "" : `<meta name="immichmerge-version" content="${version}">`;
}

beforeEach(() => {
  vi.useFakeTimers();
  builtAs("1.0.0");
});

afterEach(() => {
  cleanup();
  builtAs(null);
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function Polled() {
  const { data } = usePolled<{ tool?: { version?: string } }>("/api/status");
  return <UpdateNotice version={data?.tool?.version} />;
}

function serve(...versions: (string | undefined | null)[]) {
  let next = 0;
  vi.stubGlobal("fetch", () => {
    const version = versions[Math.min(next++, versions.length - 1)];
    return Promise.resolve(
      version === null
        ? { headers: FROM_APP, ok: false, status: 502, text: () => Promise.resolve("{}") }
        : { headers: FROM_APP, ok: true, status: 200, json: () => Promise.resolve({ tool: { version } }) },
    );
  });
}

const poll = (ms = POLL_MS) => act(() => vi.advanceTimersByTimeAsync(ms));
const notice = () => screen.queryByRole("group", { name: SENTENCE });
const announced = () => screen.getByRole("status").textContent;

describe("UpdateNotice", () => {
  it("says so once a later answer names another version, in a live region that was there before", async () => {
    serve("1.0.0", "1.0.1");
    render(<Polled />);
    await poll(0);
    const region = screen.getByRole("status");
    expect(notice()).toBeNull();
    expect(region.textContent).toBe("");
    await poll();
    expect(notice()?.getAttribute("title")).toBe(SENTENCE);
    expect(screen.getByRole("status")).toBe(region);
    expect(region.textContent).toBe(SENTENCE);
  });

  it.each([
    ["the same version", "1.0.0"],
    ["no version", undefined],
    ["a failed poll", null],
  ])("shows nothing after %s", async (_name, later) => {
    serve("1.0.0", later);
    render(<Polled />);
    await poll(0);
    await poll();
    expect(notice()).toBeNull();
    expect(announced()).toBe("");
  });

  it.each([
    ["no version", undefined],
    ["a failed poll", null],
  ])("stays shown after %s", async (_name, later) => {
    serve("1.0.0", "1.0.1", later);
    render(<Polled />);
    await poll(0);
    await poll();
    await poll();
    expect(notice()).not.toBeNull();
  });

  it("goes away when the server is back on the version of the page", async () => {
    serve("1.0.0", "1.0.1", "1.0.0");
    render(<Polled />);
    await poll(0);
    await poll();
    expect(notice()).not.toBeNull();
    await poll();
    expect(notice()).toBeNull();
    expect(announced()).toBe("");
  });

  it("says so at the first answer in a page the browser brought back from before the update", async () => {
    serve("1.0.1");
    render(<Polled />);
    await poll(0);
    expect(notice()).not.toBeNull();
    expect(announced()).toBe(SENTENCE);
  });

  it("shows nothing in a page whose build was given no version", async () => {
    builtAs(null);
    serve("1.0.0", "1.0.1");
    render(<Polled />);
    await poll(0);
    await poll();
    expect(notice()).toBeNull();
    expect(announced()).toBe("");
  });

  it("reloads the page from its button, and not before", async () => {
    const reload = vi.fn();
    vi.stubGlobal("location", { ...window.location, reload });
    serve("1.0.0", "1.0.1");
    render(<Polled />);
    await poll(0);
    await poll();
    expect(reload).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Reload" }));
    expect(reload).toHaveBeenCalledOnce();
  });
});
