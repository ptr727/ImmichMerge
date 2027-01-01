import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { scanNote } from "./merge";
import { OrientationSources } from "./OrientationPage";
import { FROM_APP, PROXY_REPLIES, proxied } from "./testStubs";

function serve(answers: Record<string, { status: number; body: unknown }>): { url: string; body: unknown }[] {
  const posts: { url: string; body: unknown }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string, init?: RequestInit) => {
      posts.push({ url, body: JSON.parse(String(init?.body)) });
      const { status, body } = answers[url];
      return Promise.resolve({ headers: FROM_APP, ok: status < 400, status, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });
    }),
  );
  return posts;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("OrientationSources", () => {
  it("runs the duplicate scan and reports what it did, then asks for a fresh read", async () => {
    const posts = serve({ "/api/orientation/scan": { status: 200, body: { pairs: 2, added: 4, updated: 0, kept: 0, unscored: 1, error: "a and b: timed out" } } });
    const onChanged = vi.fn();
    render(<OrientationSources onChanged={onChanged} />);
    fireEvent.click(screen.getByRole("button", { name: "Scan duplicates" }));
    await waitFor(() => expect(screen.getByTestId("source-note").textContent).toBe(
      "Duplicate scan: 2 pairs, 4 added, 0 updated, 0 kept. Not scored, so no proposed turn: 1 pair. First failure: a and b: timed out",
    ));
    expect(posts).toEqual([{ url: "/api/orientation/scan", body: { source: "duplicates" } }]);
    expect(onChanged).toHaveBeenCalledTimes(1);
  });

  it.each(PROXY_REPLIES)("says after %s that it is not known whether the scan started, and asks for a fresh read", async (_name, reply, reason) => {
    serve({});
    proxied((url) => url === "/api/orientation/scan", reply);
    const onChanged = vi.fn();
    render(<OrientationSources onChanged={onChanged} />);
    fireEvent.click(screen.getByRole("button", { name: "Scan duplicates" }));
    await waitFor(() => expect(screen.getByTestId("source-note").textContent).toBe(`Not known whether the duplicate scan started: ${reason}.`));
    expect(onChanged).toHaveBeenCalledTimes(1);
  });

  it("says why a scan was refused", async () => {
    serve({ "/api/orientation/scan": { status: 409, body: { detail: "A duplicate scan is already running" } } });
    const onChanged = vi.fn();
    render(<OrientationSources onChanged={onChanged} />);
    fireEvent.click(screen.getByRole("button", { name: "Scan duplicates" }));
    await waitFor(() => expect(screen.getByTestId("source-note").textContent).toBe("The duplicate scan failed: A duplicate scan is already running"));
    expect(onChanged).not.toHaveBeenCalled();
  });

  it("sends a preset prompt with its limit and closes on success", async () => {
    const posts = serve({ "/api/orientation/search": { status: 200, body: { results: 3, rejected: 1, added: 2, updated: 0, kept: 0 } } });
    render(<OrientationSources onChanged={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Smart search" }));
    fireEvent.click(screen.getByRole("button", { name: "an upside-down photo" }));
    fireEvent.change(screen.getByRole("spinbutton"), { target: { value: "25" } });
    fireEvent.click(screen.getByRole("button", { name: "Search" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(posts[0].body).toEqual({ prompt: "an upside-down photo", limit: 25 });
    expect(screen.getByTestId("source-note").textContent).toBe("Smart search: 3 results, 2 added, 0 updated, 0 kept, 1 is not an image the tab can turn.");
  });

  it("refuses a search limit outside 1 to 1000 before sending it", () => {
    serve({});
    render(<OrientationSources onChanged={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Smart search" }));
    const search = screen.getByRole("button", { name: "Search" }) as HTMLButtonElement;
    fireEvent.change(screen.getByRole("spinbutton"), { target: { value: "1001" } });
    expect(search.disabled).toBe(true);
    fireEvent.change(screen.getByRole("spinbutton"), { target: { value: "" } });
    expect((screen.getByRole("spinbutton") as HTMLInputElement).value).toBe("");
    expect(search.disabled).toBe(true);
    fireEvent.change(screen.getByRole("spinbutton"), { target: { value: "1000" } });
    expect(search.disabled).toBe(false);
  });

  it("offers no CSV import", () => {
    serve({});
    render(<OrientationSources onChanged={vi.fn()} />);
    expect(screen.queryByRole("button", { name: "Import CSV" })).toBeNull();
  });

  it("leaves the unscored and failure parts out of a scan note that has none", () => {
    expect(scanNote({ pairs: 1, added: 2, updated: 0, kept: 0, unscored: 0, error: null })).toBe("Duplicate scan: 1 pair, 2 added, 0 updated, 0 kept.");
  });

  it("says the Smart search Cancel only stops waiting while a search runs", async () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(<OrientationSources onChanged={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Smart search" }));
    const dialog = screen.getByRole("dialog", { name: "Smart search" });
    expect(within(dialog).getByRole("button", { name: "Cancel" }).getAttribute("title")).toBe("Close this dialog without searching (Esc)");
    fireEvent.click(within(dialog).getByRole("button", { name: "Search" }));
    await waitFor(() => expect(within(dialog).getByTitle("Close this dialog and stop waiting. The search may still finish on the server and add suspects (Esc)")).toBeTruthy());
    expect(within(dialog).getByTitle("Stop waiting for the search. It may still finish on the server.")).toBeTruthy();
  });
});
