import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, ProxyError } from "./api";
import { UnknownStart, followStart } from "./lostStart";
import { FROM_APP, PROXY_REPLIES, proxied } from "./testStubs";
import type { MergeRun } from "./types";

const run = (anchor: string) => ({ run_id: "9", kind: "merge", anchor_id: anchor, state: "running" }) as unknown as MergeRun;

const reply = (status: number, body: unknown) =>
  Promise.resolve({ headers: FROM_APP, ok: status < 300, status, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) });

const serve = (current: unknown, status = 200) => vi.stubGlobal("fetch", vi.fn(() => reply(status, current)));

const follow = (sent: Promise<MergeRun>) => followStart(sent, "the merge", (found) => found.kind === "merge" && found.anchor_id === "asked");

const failure = (sent: Promise<MergeRun>) => follow(sent).then(() => Promise.reject(new Error("followed")), (error: unknown) => error as UnknownStart);

afterEach(() => vi.unstubAllGlobals());

describe("followStart", () => {
  it("passes on an answered start and a refusal without reading", async () => {
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);
    await expect(follow(Promise.resolve(run("asked")))).resolves.toEqual(run("asked"));
    const refusal = new ApiError(409, "A merge is already running");
    await expect(follow(Promise.reject(refusal))).rejects.toBe(refusal);
    expect(fetch).not.toHaveBeenCalled();
  });

  it.each(PROXY_REPLIES)("follows the run asked for after %s", async (_name, _reply, reason) => {
    serve(run("asked"));
    const status = Number(reason.slice(-3));
    await expect(follow(Promise.reject(new ProxyError(status)))).resolves.toEqual(run("asked"));
  });

  it("names another run of the same kind, and offers it", async () => {
    serve(run("other"));
    const error = await failure(Promise.reject(new TypeError("Failed to fetch")));
    expect(error).toBeInstanceOf(UnknownStart);
    expect(error.message).toBe("Not known whether the merge started: the server did not answer. A workbench merge is active. Check the recent runs before you try again.");
    expect(error.active).toEqual(run("other"));
  });

  it("does not say the run did not start where no run is active", async () => {
    serve({ detail: "No run" }, 404);
    const error = await failure(Promise.reject(new ProxyError(504)));
    expect(error.message).toBe("Not known whether the merge started: something between this page and the tool answered HTTP 504. Check the recent runs before you try again.");
    expect(error.active).toBeNull();
  });

  it("says so where the active run cannot be read either", async () => {
    serve(run("asked"));
    proxied((url) => url === "/api/merge/current", PROXY_REPLIES[0][1]);
    const error = await failure(Promise.reject(new ProxyError(504)));
    expect(error.message).toContain("Not known whether the merge started");
    expect(error.message).toContain("The active run could not be read: ");
    expect(error.message).toContain("Check the recent runs before you try again.");
    expect(error.active).toBeNull();
  });
});
