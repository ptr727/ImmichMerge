import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, FACE_CROP_VERSION, ProxyError, afterLead, detailText, faceUrl, getJson, isLostAnswer, notKnown, postJson, putJson, fixedImageUrl, readCurrentRun, suspectImageUrl, suspectsUrl } from "./api";
import { FROM_APP } from "./testStubs";

describe("detailText", () => {
  it("reads a string detail", () => {
    expect(detailText({ detail: "A merge is already running" }, 409)).toBe("A merge is already running");
  });

  it("joins validation items", () => {
    expect(detailText({ detail: [{ msg: "field required" }, { msg: "bad id" }] }, 422)).toBe("field required; bad id");
  });

  it("reads the store's error object", () => {
    expect(detailText({ detail: { state: "loading", error: null } }, 503)).toBe("The server answered HTTP 503");
    expect(detailText({ detail: { state: "error", error: "no database" } }, 503)).toBe("no database");
  });

  it("falls back to the status", () => {
    expect(detailText(null, 502)).toBe("The server answered HTTP 502");
  });
});

describe("faceUrl", () => {
  it("carries the size and the crop version, so a crop cached before a rule change is never reused", () => {
    expect(FACE_CROP_VERSION).toBeGreaterThan(1);
    expect(faceUrl("face a/1", 320)).toBe(`/img/face/face%20a%2F1?s=320&v=${FACE_CROP_VERSION}`);
  });
});

describe("postJson and putJson", () => {
  afterEach(() => vi.unstubAllGlobals());

  const answer = (status: number, body: string) =>
    vi.fn<typeof fetch>(() => Promise.resolve(new Response(body, { status, headers: FROM_APP })));

  it("send the method and the JSON body and return the parsed answer", async () => {
    const fetchMock = answer(200, '{"ok":true}');
    vi.stubGlobal("fetch", fetchMock);
    await expect(putJson("/api/x", { a: 1 })).resolves.toEqual({ ok: true });
    await postJson("/api/y", { b: 2 });
    expect(fetchMock.mock.calls[0][1]).toMatchObject({ method: "PUT", body: '{"a":1}' });
    expect(fetchMock.mock.calls[1][1]).toMatchObject({ method: "POST", body: '{"b":2}' });
    for (const [, init] of fetchMock.mock.calls) {
      expect(init?.headers).toEqual({ "Content-Type": "application/json", "ImmichMerge-Client": "page" });
    }
  });

  it("throw the server's detail, and the status when the body is not JSON", async () => {
    vi.stubGlobal("fetch", answer(409, '{"detail":"Not now"}'));
    await expect(putJson("/api/x", {})).rejects.toMatchObject({ status: 409, message: "Not now" });
    vi.stubGlobal("fetch", answer(502, "<html>"));
    const error: unknown = await postJson("/api/x", {}).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).message).toBe("The server answered HTTP 502");
  });
});

describe("getJson", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("sends a plain GET and throws the server's detail", async () => {
    const fetchMock = vi.fn().mockResolvedValue({ headers: FROM_APP, ok: false,status: 503, text: () => Promise.resolve('{"detail":"IMMICHMERGE_DATABASE_URL is not set"}') });
    vi.stubGlobal("fetch", fetchMock);
    await expect(getJson("/api/orientation/suspects")).rejects.toMatchObject({ status: 503, message: "IMMICHMERGE_DATABASE_URL is not set" });
    expect(fetchMock.mock.calls[0][1]).toEqual({ signal: undefined });
  });

  it("rejects a successful answer whose body is not JSON", async () => {
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response("<html>", { status: 200, headers: FROM_APP }))));
    await expect(getJson("/api/store")).rejects.toThrow(SyntaxError);
    await expect(postJson("/api/merge", {})).rejects.toThrow(SyntaxError);
  });
});

describe("a reply without the app's header", () => {
  afterEach(() => vi.unstubAllGlobals());

  const proxy = (status: number, body: string) => vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(new Response(body, { status }))));

  it.each([
    [504, "<html>"],
    [200, '{"ok":true}'],
    [404, '{"detail":"Not found"}'],
  ])("is a proxy's at HTTP %i, for a read and a write alike", async (status, body) => {
    proxy(status, body);
    for (const request of [getJson("/api/x"), postJson("/api/x", {}), putJson("/api/x", {})]) {
      const error: unknown = await request.catch((e: unknown) => e);
      expect(error).toBeInstanceOf(ProxyError);
      expect((error as ProxyError).status).toBe(status);
    }
  });

  it("is not read as no run being active", async () => {
    proxy(404, "{}");
    await expect(readCurrentRun()).rejects.toBeInstanceOf(ProxyError);
  });

  it("leaves a write's outcome unknown, unlike a refusal of the app and an abort", () => {
    expect(isLostAnswer(new ProxyError(504))).toBe(true);
    expect(isLostAnswer(new TypeError("Failed to fetch"))).toBe(true);
    expect(isLostAnswer(new ApiError(409, "Not now"))).toBe(false);
    expect(isLostAnswer(new DOMException("aborted", "AbortError"))).toBe(false);
    expect(notKnown("to be saved", new ProxyError(504))).toBe("Not known to be saved: something between this page and the tool answered HTTP 504.");
    expect(notKnown("whether the stop arrived", new SyntaxError("bad"))).toBe("Not known whether the stop arrived: its answer could not be read.");
    expect(afterLead("The retry failed", "Not known whether the refresh started: the server did not answer.", true)).toBe("Not known whether the refresh started: the server did not answer.");
    expect(afterLead("The retry failed", "Disk full", false)).toBe("The retry failed: Disk full");
  });
});

describe("orientation URLs", () => {
  it("leaves out an unset source and status", () => {
    expect(suspectsUrl({ source: null, status: null, faces: "any" }, 0, 100)).toBe("/api/orientation/suspects?faces=any&limit=100&offset=0");
    expect(suspectsUrl({ source: "import", status: "partner fixed", faces: "none" }, 200, 50)).toBe(
      "/api/orientation/suspects?faces=none&limit=50&offset=200&source=import&status=partner+fixed",
    );
  });

  it("asks for the edited preview only where the asset has edits, keyed by the fingerprint", () => {
    expect(suspectImageUrl({ asset_id: "a/1", edits: [], edits_fingerprint: "f0" })).toBe("/img/asset/a%2F1?size=preview&f=f0");
    expect(suspectImageUrl({ asset_id: "a", edits: [{ action: "rotate", parameters: { angle: 90 } }], edits_fingerprint: "f1" })).toBe(
      "/img/asset/a?size=preview&edited=true&f=f1",
    );
  });

  it("asks for the unedited preview of a fixed asset left with no edits", () => {
    expect(fixedImageUrl({ asset_id: "a", edited: false, edits_fingerprint: "f0" })).toBe("/img/asset/a?size=preview&f=f0");
    expect(fixedImageUrl({ asset_id: "a", edited: true, edits_fingerprint: "f1" })).toBe("/img/asset/a?size=preview&edited=true&f=f1");
  });
});
